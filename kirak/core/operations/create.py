# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from fastapi import HTTPException
from typing import Any, Dict, List, Optional
from ..redact import payload_shape
from ..utils.model_manager import ModelManager
from ..utils.validators import ModelValidator
from ..utils.serializer import ModelSerializer
from ..utils.query_builder import build_insert_query
from ..utils.route_parameters import crud_params
from ..utils.db_conn import conn_ctx, lacks_transactions, txn_ctx
from ..utils.query_cache import invalidate_after_write
from ..exceptions import KirakException, ValidationError, PermissionDenied, NotFoundError, DatabaseError
from ..database.exceptions import IntegrityError as DatabaseIntegrityError
from ..utils.validators import constraint_violation_message, unique_key_message
from ..access import AccessPolicyEngine
from ..access_levels import SYSTEM_ROLE
from ..builtin_models import TENANT_MEMBERS_MODEL
from ..context import SYSTEM_USER
from ..utils.row_check import check_new_row
from ..utils.ids import is_uuid_id, new_id
from ..utils.tenant_rows import creator_membership, is_tenant_table, membership_insert, resolve_create_tenants


async def _auto_increment_step(cur) -> int:
    """MySQL: the step between auto-increment ids in this session (above 1 in clustered setups)."""
    await cur.execute("SELECT @@session.auto_increment_increment AS step")
    row = await cur.fetchone()
    return int(row["step"])


def _consecutive_ids(first_id: int, step: int, count: int) -> List[int]:
    """The ids of a multi-row INSERT on MySQL, which has no RETURNING. InnoDB reserves one
    contiguous block for a statement whose row count is known up front (a multi-row
    INSERT ... VALUES without explicit ids), in every innodb_autoinc_lock_mode, so the ids
    are the first one (lastrowid) and then every `step`, in the order of the rows."""
    return [first_id + i * step for i in range(count)]


async def _existing_keys(cur, table_name: str, columns: List[str], records: List[Dict[str, Any]], dialect) -> set:
    """The value tuples of columns, among those of records, that a row of the table already has.
    Read in parts that stay under the statement's parameter and OR limits."""
    qi = dialect.quote_identifier
    step = max(1, (dialect.max_params or len(records) * len(columns)) // len(columns))
    step = min(step, dialect.max_or_terms or step)
    found = set()
    for start in range(0, len(records), step):
        groups, params = [], []
        for record in records[start:start + step]:
            terms = []
            for column in columns:
                terms.append(f"{qi(column)} = {dialect.placeholder(len(params))}")
                params.append(record[column])
            groups.append(f"({' AND '.join(terms)})")
        await cur.execute(f"SELECT {', '.join(qi(column) for column in columns)} FROM {qi(table_name)} "
                          f"WHERE {' OR '.join(groups)}", tuple(params))
        found.update(tuple(row[column] for column in columns) for row in await cur.fetchall())
    return found


async def _insert_with_membership(kirak, conn, table_name: str, row: Dict[str, Any], membership: Dict[str, Any],
                                  is_uuid_pk: bool) -> Any:
    """Insert a tenant and its creator's membership in one batch(), on a database without
    transactions: both are written or neither. Returns the tenant's id."""
    tenant_insert = (build_insert_query(table_name, list(row), kirak.db.dialect, returning="id"), tuple(row.values()))
    member_insert = membership_insert(kirak, membership, row["id"] if is_uuid_pk else None)
    cursors = await conn.batch([tenant_insert, member_insert])
    return (await cursors[0].fetchone())["id"]


async def _bulk_create(kirak, model_name: str, bulk_data: List[Dict[str, Any]], current_user: Any, batch_size: int = None, chunk_size: int = None, conn=None) -> Dict[str, Any]:
    """Handle bulk create operations with chunked validation + batched INSERT.

    chunk_size -- how many records to validate + insert per memory cycle (default: all at once)
    batch_size -- how many records per single INSERT statement (auto-capped by PG param limit)
    """

    kirak.logger.debug(f"[BULK_CREATE] Model: {model_name}, Records: {len(bulk_data)}")

    try:
        role = current_user['role']

        # Phase 1 -- Permissions (runs once, outside chunk loop)
        model_config = ModelManager.get_model_config(kirak.models, model_name)
        if not model_config:
            raise NotFoundError(f"Model {model_name} not found")

        # Access check (three-path: access / auth / dev) -- no dialect needed for create permission
        allowed, _rls_fragment, _rls_params, _rls_idx = AccessPolicyEngine.check_and_get_rls(
            model_config, "create", current_user, None, 0
        )
        if not allowed:
            raise PermissionDenied(f"Role {role} not authorized to create {model_name}")

        # Ownership fields to inject into every record (access block only).
        # extract_create_fields handles simple "field = {variable}" conditions.
        # If the rule's own condition is anything else (OR, AND, subquery), bulk create would
        # silently bypass it -- reject the operation to be safe. Decided from the rule, not from
        # rls_fragment: on a tenant model every caller but system gets one, and the tenant is
        # pinned per record below instead.
        ownership_fields = AccessPolicyEngine.extract_create_fields(model_config, "create", current_user)
        if is_tenant_table(model_config) and role != SYSTEM_ROLE:
            raise ValidationError(f"Bulk create on {model_name} is not supported: create one tenant at a time")
        if AccessPolicyEngine.write_check_condition(model_config, "create", current_user) is not None:
            raise PermissionDenied(
                f"Bulk create on {model_name} is not supported when the model has "
                f"complex row-level security conditions. Use single-record create instead."
            )
        # A simple equality condition ("team_id = {team_id}") is pinned by injecting the
        # claim's value with no DB round trip; a caller whose token lacks that claim must be
        # refused here too, or the row is inserted with that column NULL instead of
        # failing closed like every other row-rule path -- unless the model's own fetch/search
        # rule already makes a NULL owner reachable on purpose (e.g. a guest's conversation,
        # `fetch: "user_id = {user_id} OR user_id IS NULL"`): that is a deliberate shared row,
        # not an orphan, and allows_null_owner() tells the two apart. Same claim for every
        # record in the batch, so one check up front refuses the whole bulk create -- nothing
        # is inserted.
        missing_claims = [
            field for field, value in ownership_fields.items()
            if value is None and not AccessPolicyEngine.allows_null_owner(model_config, field, role)
        ]
        if missing_claims:
            raise PermissionDenied(
                f"Bulk create on {model_name} refused: the '{missing_claims[0]}' row-rule "
                f"claim is missing from your token"
            )

        allowed_write_fields = ModelManager.writable_fields(model_config, role)
        if not allowed_write_fields:
            raise PermissionDenied(f"No writable fields for role {role}")

        table_name = model_config.get("table", model_name)
        dialect = kirak.db.dialect if hasattr(kirak.db, 'dialect') else None
        fields_config = model_config.get("schema", {})
        unique_fields = [f for f, cfg in fields_config.items() if cfg.get("unique", False)]
        unique_indexes = [entry["columns"] for entry in model_config.get("indexes") or []
                          if entry.get("unique") and entry.get("columns")]
        max_params = dialect.max_params if dialect else None
        # A UUID primary key has no database default: each record gets one here, as in single create
        is_uuid_pk = is_uuid_id(model_config)

        def get_placeholder(index: int) -> str:
            if dialect:
                return dialect.placeholder(index)
            return "%s"

        # Accumulators across all chunks
        total_inserted_ids = []
        total_inserted_count = 0
        total_failed_records = []

        # chunk_size controls memory: only N records live in memory at a time
        effective_chunk_size = chunk_size or len(bulk_data)

        # Captured before the `as conn` rebind below -- conn is only None here
        # if the caller (REST) never injected one; invalidate_after_write needs
        # that original None-ness, not the acquired connection object.
        injected_conn = conn

        # No transactions: the INSERTs are collected and sent in one batch() at the end instead. A later
        # chunk's unique check then does not see an earlier chunk's rows: a duplicate across
        # chunks fails the batch (nothing inserted), as a duplicate within one chunk does.
        batched = lacks_transactions(dialect)
        pending_inserts = []

        # One connection + one outer transaction spans ALL chunks so a failure in any
        # chunk rolls back everything already written (no partial commits).
        async with (conn_ctx if batched else txn_ctx)(kirak, conn) as conn:
            for chunk_start in range(0, len(bulk_data), effective_chunk_size):
                chunk = bulk_data[chunk_start:chunk_start + effective_chunk_size]

                kirak.logger.debug(
                    f"[BULK_CREATE] Processing chunk {chunk_start}..{chunk_start + len(chunk)} "
                    f"of {len(bulk_data)}"
                )

                # Phase 2 -- validation (Python only, but for the tenant's parents)
                valid_records = []
                failed_records = []
                validated_records = []

                for record in chunk:
                    validated_data = {}
                    record_valid = True

                    for field_name, value in record.items():
                        if field_name in allowed_write_fields:
                            try:
                                validated_field, validated_value = ModelValidator.validate_field_value(
                                    model_config, field_name, value, action="create"
                                )
                                validated_data[validated_field] = validated_value
                            except ValueError as e:
                                field_config = fields_config.get(field_name, {})
                                label = field_config.get("label", field_name)
                                failed_records.append({
                                    "record": record,
                                    "error": f"Validation failed for {label}: {str(e)}"
                                })
                                record_valid = False
                                break
                        elif ModelManager.write_error(model_config, field_name):
                            failed_records.append({"record": record,
                                                   "error": ModelManager.write_error(model_config, field_name)})
                            record_valid = False
                            break
                        else:
                            kirak.logger.warning(f"Field {field_name} not writable by role {role}, skipping")

                    if record_valid and validated_data:
                        validated_records.append((record, validated_data))

                # The tenant of each record, with one read per relationship field for the chunk. A
                # record that cannot have one refuses the whole bulk create.
                await resolve_create_tenants(kirak, conn, model_name, model_config, current_user,
                                             [validated_data for _, validated_data in validated_records])

                for record, validated_data in validated_records:
                    record_valid = True
                    # Inject ownership fields from access block
                    for field, value in ownership_fields.items():
                        if field in validated_data and validated_data[field] != value:
                            failed_records.append({
                                "record": record,
                                "error": f"Cannot override '{field}': restricted by access policy"
                            })
                            record_valid = False
                            break
                        validated_data[field] = value

                    if record_valid and validated_data:
                        missing = ModelValidator.missing_required_fields(model_config, validated_data)
                        if missing:
                            failed_records.append({
                                "record": record,
                                "error": f"Missing required field(s): {', '.join(missing)}"
                            })
                            record_valid = False

                    if record_valid and validated_data:
                        validated_data = ModelManager.add_system_fields(model_config, validated_data, action="create")
                        if is_uuid_pk and "id" not in validated_data:
                            validated_data = {"id": new_id(model_config), **validated_data}
                        ModelSerializer.encode_json_columns(model_config, validated_data)
                        valid_records.append(validated_data)

                # Phase 3 -- Unique constraint check for this chunk (reuses outer conn)
                if unique_fields and valid_records:
                    async with conn.cursor() as cur:
                        for unique_field in unique_fields:
                            values = [
                                r[unique_field] for r in valid_records
                                if unique_field in r and r[unique_field] is not None
                            ]
                            if not values:
                                continue

                            quf = dialect.quote_identifier(unique_field) if dialect else f'"{unique_field}"'
                            existing_values = set()
                            step = max_params or len(values)
                            for start in range(0, len(values), step):
                                part = values[start:start + step]
                                placeholders = ", ".join([get_placeholder(i) for i in range(len(part))])
                                check_sql = f"SELECT {quf} FROM {dialect.quote_identifier(table_name) if dialect else table_name} WHERE {quf} IN ({placeholders})"
                                await cur.execute(check_sql, tuple(part))
                                existing_values.update(row[unique_field] for row in await cur.fetchall())

                            if existing_values:
                                new_valid = []
                                for r in valid_records:
                                    if r.get(unique_field) is not None and r.get(unique_field) in existing_values:
                                        failed_records.append({
                                            "record": r,
                                            "error": f"Duplicate value for unique field '{unique_field}': {r.get(unique_field)}"
                                        })
                                    else:
                                        new_valid.append(r)
                                valid_records = new_valid

                # Unique indexes: a record whose combination of values a row already has
                for columns in unique_indexes:
                    keyed = [r for r in valid_records if all(r.get(column) is not None for column in columns)]
                    if not keyed:
                        continue
                    async with conn.cursor() as cur:
                        existing_keys = await _existing_keys(cur, table_name, columns, keyed, dialect)
                    new_valid = []
                    for r in valid_records:
                        if tuple(r.get(column) for column in columns) in existing_keys:
                            failed_records.append({"record": r, "error": unique_key_message(model_config, columns, r)})
                        else:
                            new_valid.append(r)
                    valid_records = new_valid

                # Phase 4 -- Skip chunk if nothing valid
                total_failed_records.extend(failed_records)
                if not valid_records:
                    continue

                # Phase 5 -- Build flat params for this chunk only
                all_columns = list(dict.fromkeys(k for r in valid_records for k in r.keys()))
                flat_params = []
                for record in valid_records:
                    for col in all_columns:
                        flat_params.append(record.get(col, None))

                # Phase 6 -- Batched INSERT for this chunk (reuses outer conn + transaction)
                num_cols = len(all_columns)
                if max_params:
                    max_safe = max_params // num_cols
                    effective_batch = min(batch_size, max_safe) if batch_size else max_safe
                else:
                    effective_batch = batch_size or len(valid_records)

                async with conn.cursor() as cur:
                    id_step = None
                    if not (dialect and dialect.supports_returning) and not is_uuid_pk:
                        id_step = await _auto_increment_step(cur)
                    for batch_start in range(0, len(valid_records), effective_batch):
                        batch_records = valid_records[batch_start:batch_start + effective_batch]
                        batch_params = flat_params[
                            batch_start * num_cols:(batch_start + len(batch_records)) * num_cols
                        ]

                        sql_query = build_insert_query(
                            table_name, all_columns, dialect,
                            returning="id", row_count=len(batch_records)
                        )

                        kirak.logger.debug(
                            f"Bulk Create INSERT batch {batch_start}..{batch_start + len(batch_records)}: "
                            f"{len(batch_records)} records, {len(batch_params)} params"
                        )

                        if batched:
                            pending_inserts.append((sql_query, tuple(batch_params)))
                            total_inserted_count += len(batch_records)
                            continue

                        await cur.execute(sql_query, tuple(batch_params))

                        if dialect and dialect.supports_returning:
                            batch_rows = await cur.fetchall()
                            batch_ids = [row["id"] for row in batch_rows]
                        elif is_uuid_pk:
                            batch_ids = [record["id"] for record in batch_records]
                        else:
                            batch_ids = _consecutive_ids(cur.lastrowid, id_step, len(batch_records))
                        total_inserted_ids.extend(batch_ids)
                        total_inserted_count += len(batch_records)

                # chunk + valid_records + flat_params go out of scope here -> garbage collected

            if pending_inserts:
                for cur in await conn.batch(pending_inserts):
                    total_inserted_ids.extend(row["id"] for row in await cur.fetchall())

        if total_inserted_count == 0 and total_failed_records:
            raise ValidationError("No valid records to insert", details={"failed_records": total_failed_records})

        message = f"Bulk create completed: {total_inserted_count}/{len(bulk_data)} records inserted"

        await invalidate_after_write(kirak, injected_conn, model_name)

        return ModelSerializer.format_api_response(
            data={
                "inserted_count": total_inserted_count,
                "inserted_ids": total_inserted_ids,
                "failed_count": len(total_failed_records),
                "failed_records": total_failed_records,
                "total_attempted": len(bulk_data)
            },
            status=200,
            message=message,
        )

    except ValidationError:
        raise
    except PermissionDenied:
        raise
    except (HTTPException, KirakException):
        raise
    except Exception as e:
        kirak.logger.error(f"Database error in _bulk_create for model {model_name}", exc_info=True, extra={"model": model_name})
        raise DatabaseError("bulk_create", model_name)


async def _create(kirak, model_name: str, params: dict = None, current_user: Any = None, conn=None) -> Dict[str, Any]:
    """Generic create function for any model"""
    kirak.logger.debug(f"[CREATE] Model: {model_name}, Params {payload_shape(params)}")

    try:
        role = current_user['role']

        model_config = ModelManager.get_model_config(kirak.models, model_name)
        if not model_config:
            raise NotFoundError(f"Model {model_name} not found")

        # Access check (three-path: access / auth / dev)
        allowed, _rls_fragment, _rls_params, _rls_idx = AccessPolicyEngine.check_and_get_rls(
            model_config, "create", current_user, None, 0
        )
        if not allowed:
            raise PermissionDenied(f"Role {role} not authorized to create {model_name}")

        # Ownership fields to inject (access block only)
        ownership_fields = AccessPolicyEngine.extract_create_fields(model_config, "create", current_user)
        # A simple equality condition ("team_id = {team_id}") is pinned by injecting the
        # claim's value with no DB round trip; a caller whose token lacks that claim must be
        # refused here too, or the row is inserted with that column NULL instead of
        # failing closed like every other row-rule path -- unless the model's own fetch/search
        # rule already makes a NULL owner reachable on purpose (e.g. a guest's conversation,
        # `fetch: "user_id = {user_id} OR user_id IS NULL"`): that is a deliberate shared row,
        # not an orphan, and allows_null_owner() tells the two apart.
        missing_claims = [
            field for field, value in ownership_fields.items()
            if value is None and not AccessPolicyEngine.allows_null_owner(model_config, field, role)
        ]
        if missing_claims:
            raise PermissionDenied(
                f"Cannot create {model_name}: the '{missing_claims[0]}' row-rule claim is "
                f"missing from your token"
            )

        params = crud_params("create", params)
        create_data = params.get("data") or {}
        # The create rule's owner field alone is a row: a model whose other fields the app sets
        # (a balance, a cart, a subscription record) is created with no data from the caller.
        owner_only = not create_data and not isinstance(params.get("data"), list) and bool(ownership_fields)

        allowed_write_fields = ModelManager.writable_fields(model_config, role)
        if not allowed_write_fields and not owner_only:
            raise PermissionDenied(f"No writable fields for role {role}")

        # Get dialect for database-agnostic query building
        dialect = kirak.db.dialect if hasattr(kirak.db, 'dialect') else None

        # Route list payloads to bulk create (same pattern as _update -> _bulk_update)
        if isinstance(create_data, list):
            if not create_data:
                raise ValidationError("No data provided for bulk create")
            batch_size = params.get("batch_size") if params else None
            chunk_size = params.get("chunk_size") if params else None
            return await _bulk_create(kirak, model_name, create_data, current_user, batch_size, chunk_size, conn=conn)

        # Captured before the `as conn` rebind below -- see _bulk_create's comment.
        injected_conn = conn
        # A user's new tenant and their membership of it are written together: in one
        # transaction, or in one batch() on a database without transactions.
        membership = creator_membership(model_config, current_user)
        membership_batched = membership is not None and lacks_transactions(dialect)
        ctx = txn_ctx if membership is not None and not membership_batched else conn_ctx

        async with ctx(kirak, conn) as conn:
            async with conn.cursor() as cur:
                if not create_data and not owner_only:
                    raise ValidationError("No data provided for creation")

                table_name = model_config.get("table", model_name)
                validated_data = {}

                # Validate each field
                for field_name, value in create_data.items():
                    if field_name in allowed_write_fields:
                        try:
                            validated_field, validated_value = ModelValidator.validate_field_value(
                                model_config, field_name, value, action="create"
                            )
                            validated_data[validated_field] = validated_value

                        except ValueError as e:
                            field_config = model_config.get("schema", {}).get(field_name, {})
                            label = field_config.get("label", field_name)
                            raise ValidationError(f"Validation failed for {label}: {str(e)}") from None
                    elif ModelManager.write_error(model_config, field_name):
                        raise ValidationError(ModelManager.write_error(model_config, field_name), field=field_name)
                    else:
                        kirak.logger.warning(f"Field {field_name} not writable by role {role}, skipping")

                if not validated_data and not owner_only:
                    raise PermissionDenied("No valid fields to insert")

                await resolve_create_tenants(kirak, conn, model_name, model_config, current_user, [validated_data])

                # Inject ownership fields from access block
                for field, value in ownership_fields.items():
                    if field in validated_data and validated_data[field] != value:
                        raise PermissionDenied(f"Cannot override '{field}': restricted by access policy")
                    validated_data[field] = value

                missing = ModelValidator.missing_required_fields(model_config, validated_data)
                if missing:
                    raise ValidationError(f"Missing required field(s): {', '.join(missing)}")

                # Add system fields
                validated_data = ModelManager.add_system_fields(model_config, validated_data, action="create")

                # UUID PK: inject a Python-generated UUID when id_type is "uuid" or "uuid7" so
                # the same INSERT works for both MySQL and PostgreSQL without relying
                # on DB-side UUID generation.
                is_uuid_pk = is_uuid_id(model_config)
                if is_uuid_pk and "id" not in validated_data:
                    validated_data = {"id": new_id(model_config), **validated_data}

                ModelSerializer.encode_json_columns(model_config, validated_data)

                await check_new_row(cur, model_config, model_name, table_name, "create", current_user,
                                    validated_data, dialect)

                # Build INSERT query using dialect
                columns = list(validated_data.keys())
                query_params = list(validated_data.values())

                # Use RETURNING for PostgreSQL, lastrowid for MySQL.
                # UUID PKs: always read back the id from validated_data (no autoincrement).
                if membership_batched:
                    inserted_id = await _insert_with_membership(kirak, conn, table_name, validated_data,
                                                                membership, is_uuid_pk)
                elif dialect and dialect.supports_returning:
                    sql_query = build_insert_query(table_name, columns, dialect, returning="id")
                    await cur.execute(sql_query, tuple(query_params))
                    result = await cur.fetchone()
                    inserted_id = result["id"] if result else validated_data.get("id")
                else:
                    sql_query = build_insert_query(table_name, columns, dialect)
                    await cur.execute(sql_query, tuple(query_params))
                    inserted_id = validated_data.get("id") if is_uuid_pk else cur.lastrowid

                if membership is not None and not membership_batched:
                    # On this connection, in this transaction: a nested model call could not join it.
                    await _create(kirak, TENANT_MEMBERS_MODEL, {"data": {**membership, "tenant_id": inserted_id}},
                                  SYSTEM_USER, conn=conn)

        if not inserted_id:
            return ModelSerializer.format_api_response(
                data={},
                status=200,
                message="Not Inserted"
            )
        # After the commit, so no read caches the rows from before it.
        await invalidate_after_write(kirak, injected_conn, model_name)
        return ModelSerializer.format_api_response(
            data={"id": inserted_id},
            status=200,
            message=f"{model_name} created successfully",
        )

    except ValueError as e:
        # Validation errors are safe to show to users
        kirak.logger.warning(f"Validation error in _create: {e}")
        raise ValidationError(str(e))
    except PermissionError as e:
        # Permission errors are safe to show to users
        kirak.logger.warning(f"Permission error in _create: {e}")
        raise PermissionDenied(str(e))
    except (HTTPException, KirakException):
        # Preserve HTTPException with proper status codes (404, 403, etc.)
        raise
    except DatabaseIntegrityError as e:
        # The database's UNIQUE constraint is the uniqueness check (no read before the write).
        raise ValidationError(constraint_violation_message(
            model_config, model_config.get("table", model_name), e, create_data)) from None
    except Exception as e:
        # Log full error details privately
        kirak.logger.error(f"Database error in _create for model {model_name}", exc_info=True, extra={"model": model_name})
        # Raise sanitized error (prevents exposing database schema/internals)
        raise DatabaseError("create", model_name)
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from fastapi import HTTPException
from typing import Any, Dict, List, Optional
from ..redact import payload_shape
from ..utils.model_manager import ModelManager
from ..utils.validators import ModelValidator
from .fetch import _fetch
from ..utils.query_builder import parse_field_operator, build_condition, coerce_filter_value, refuse_unknown_filters
from ..utils.route_parameters import build_params, crud_params
from ..utils.serializer import ModelSerializer
from ..utils.db_conn import conn_ctx, lacks_transactions, txn_ctx
from ..utils.query_cache import invalidate_after_write
from ..exceptions import KirakException, ValidationError, PermissionDenied, NotFoundError, DatabaseError
from ..database.exceptions import IntegrityError as DatabaseIntegrityError
from ..utils.validators import constraint_violation_message
from ..access import AccessPolicyEngine
from ..utils.row_check import changed_rows_guard, check_changed_rows, needs_transaction
from ..utils.ids import is_uuid_id
from ..utils.tenant_rows import refuse_tenant_change, update_tenant_pin
from ..context import SYSTEM_USER


def _single_id_filter(model_config: Dict, where_filters: Dict) -> Any:
    """The id when the filter is exactly {"id": <one value>}, converted to the id's type; else None."""
    if list(where_filters) != ["id"] or isinstance(where_filters["id"], (list, dict)):
        return None
    return coerce_filter_value(model_config, "id", "=", where_filters["id"])

async def _bulk_update(kirak, model_name: str, bulk_data: List[Dict[str, Any]], current_user: Any, batch_size: int = None, chunk_size: int = None, conn=None) -> Dict[str, Any]:
    """Handle bulk update operations with chunked validation + batched CASE UPDATE.

    chunk_size -- how many records to validate + update per memory cycle (default: all at once)
    batch_size -- how many records per single UPDATE statement (auto-capped by PG param limit)
    """

    kirak.logger.debug(f"[BULK_UPDATE] Model: {model_name}, Records: {len(bulk_data)}")

    role = current_user['role']

    # Phase 1 -- Permissions (runs once, outside chunk loop)
    model_config = ModelManager.get_model_config(kirak.models, model_name)
    if not model_config:
        raise NotFoundError(f"Model {model_name} not found")

    dialect = kirak.db.dialect if hasattr(kirak.db, 'dialect') else None

    # Access check (three-path: access / auth / dev)
    allowed, rls_fragment, _rls_p, _rls_i = AccessPolicyEngine.check_and_get_rls(
        model_config, "update", current_user, dialect, 0
    )
    if not allowed:
        raise PermissionDenied(f"Role {role} not authorized to update {model_name}")

    # Bulk update applies changes by ID across many rows in one SQL statement.
    # A row-level security condition (e.g. "user_id = {user_id}") cannot be
    # woven into per-record WHERE clauses in that batch, so it would be silently
    # bypassed.  Reject bulk update whenever RLS is active for this model.
    if rls_fragment is not None:
        raise PermissionDenied(
            f"Bulk update on {model_name} is not supported when the model has "
            f"row-level security conditions. Use single-record update instead."
        )

    allowed_write_fields = ModelManager.writable_fields(model_config, role)
    if not allowed_write_fields:
        raise PermissionDenied(f"No writable fields for role {role}")

    table_name = model_config.get("table", model_name)
    max_params = dialect.max_params if dialect else None

    def get_placeholder(index: int) -> str:
        if dialect:
            return dialect.placeholder(index)
        return "%s"

    # Accumulators across all chunks
    total_affected = 0
    updated_ids = []
    total_failed_records = []

    # chunk_size controls memory: only N records live in memory at a time
    effective_chunk_size = chunk_size or len(bulk_data)

    # Captured before the `as conn` rebind below -- conn is only None here if
    # the caller (REST) never injected one; invalidate_after_write needs that
    # original None-ness, not the acquired connection object.
    injected_conn = conn

    # No transactions: the UPDATEs are collected and sent in one batch() at the end instead, and the
    # not-found check waits for its ids.
    batched = lacks_transactions(dialect)
    pending_updates = []
    pending_records = []

    # One connection + one outer transaction spans ALL chunks so a failure in any
    # chunk rolls back everything already written (no partial commits).
    async with (conn_ctx if batched else txn_ctx)(kirak, conn) as conn:
        for chunk_start in range(0, len(bulk_data), effective_chunk_size):
            chunk = bulk_data[chunk_start:chunk_start + effective_chunk_size]

            kirak.logger.debug(
                f"[BULK_UPDATE] Processing chunk {chunk_start}..{chunk_start + len(chunk)} "
                f"of {len(bulk_data)}"
            )

            # Phase 2 -- Python-only validation (zero DB calls)
            valid_records = []
            failed_records = []

            for record in chunk:
                record_id = record.get('id')
                if not record_id:
                    failed_records.append({"record": record, "error": "Missing ID field"})
                    continue

                try:
                    # By the model's id type, as the database returns it: the not-found check
                    # below then matches "5" to 5 and an upper-case uuid to the stored one.
                    id_type = "uuid" if is_uuid_id(model_config) else "integer"
                    record_id = ModelValidator.validate_field_type("id", record_id, id_type)
                except ValueError:
                    failed_records.append({"record": record, "error": "Invalid ID format"})
                    continue

                update_data = {k: v for k, v in record.items() if k != 'id'}

                if not update_data:
                    failed_records.append({"record": record, "error": "No update fields provided"})
                    continue

                validated_data = {}
                record_valid = True

                for field_name, value in update_data.items():
                    if field_name in allowed_write_fields:
                        try:
                            validated_field, validated_value = ModelValidator.validate_field_value(
                                model_config, field_name, value, action="update"
                            )
                            validated_data[validated_field] = validated_value
                        except ValueError as e:
                            field_config = model_config.get("schema", {}).get(field_name, {})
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
                    ModelSerializer.encode_json_columns(model_config, validated_data)
                    valid_records.append({
                        "id": record_id,
                        "validated_data": validated_data,
                        "original_record": record
                    })

            # Phase 3 -- Skip chunk if nothing valid
            total_failed_records.extend(failed_records)
            if not valid_records:
                continue

            # Phase 4 -- Collect unique fields for this chunk
            all_fields_to_update = set()
            for record in valid_records:
                all_fields_to_update.update(record["validated_data"].keys())

            if not all_fields_to_update:
                continue

            # Phase 5 -- Calculate effective batch size for this chunk
            num_fields = len(all_fields_to_update)
            params_per_record = 2 * num_fields + 1
            if max_params:
                max_safe = max_params // params_per_record
                effective_batch = min(batch_size, max_safe) if batch_size else max_safe
            else:
                effective_batch = batch_size or len(valid_records)

            # Phase 6 -- Batched CASE UPDATE for this chunk (reuses outer conn + transaction)
            chunk_updated_ids = []

            try:
                async with conn.cursor() as cur:
                    for batch_start in range(0, len(valid_records), effective_batch):
                        batch_records = valid_records[batch_start:batch_start + effective_batch]

                        case_statements = []
                        query_params = []
                        param_index = 0
                        qi = dialect.quote_identifier if dialect else lambda n: '"' + n.replace('"', '""') + '"'

                        for field in all_fields_to_update:
                            cases = []
                            qf = qi(field)
                            for record in batch_records:
                                if field in record["validated_data"]:
                                    ph_id = get_placeholder(param_index)
                                    ph_val = get_placeholder(param_index + 1)
                                    cases.append(f"WHEN id = {ph_id} THEN {ph_val}")
                                    query_params.extend([record["id"], record["validated_data"][field]])
                                    param_index += 2
                            if cases:
                                case_statements.append(
                                    f"{qf} = CASE {' '.join(cases)} ELSE {qf} END"
                                )

                        if not case_statements:
                            continue

                        batch_ids = [r["id"] for r in batch_records]
                        ids_placeholders = ','.join(
                            [get_placeholder(param_index + i) for i in range(len(batch_ids))]
                        )
                        query_params.extend(batch_ids)

                        where_clause = f"id IN ({ids_placeholders})"
                        if model_config.get("soft_delete", False):
                            where_clause += " AND deleted_at IS NULL"

                        qt = qi(table_name)
                        sql_query = f"UPDATE {qt} SET {', '.join(case_statements)} WHERE {where_clause}"
                        returning = bool(dialect and dialect.supports_returning)
                        if returning:
                            sql_query += " RETURNING id"

                        kirak.logger.debug(
                            f"Bulk Update batch {batch_start}..{batch_start + len(batch_records)}: "
                            f"{len(batch_records)} records, {len(query_params)} params"
                        )

                        if batched:
                            pending_updates.append((sql_query, tuple(query_params)))
                            continue

                        await cur.execute(sql_query, tuple(query_params))
                        total_affected += cur.rowcount

                        if returning:
                            chunk_updated_ids.extend(row["id"] for row in await cur.fetchall())
                            continue
                        # MySQL: when every id of the batch was changed, all of them exist. Fewer
                        # (an unknown id, or a row the update left as it was) needs the read.
                        if cur.rowcount == len(set(batch_ids)):
                            chunk_updated_ids.extend(batch_ids)
                            continue

                        # Collect updated IDs for this batch
                        select_ph = ','.join([get_placeholder(i) for i in range(len(batch_ids))])
                        check_sql = f"SELECT id FROM {qt} WHERE id IN ({select_ph})"
                        if model_config.get("soft_delete", False):
                            check_sql += " AND deleted_at IS NULL"
                        await cur.execute(check_sql, tuple(batch_ids))
                        batch_rows = await cur.fetchall()
                        chunk_updated_ids.extend([row["id"] for row in batch_rows])

            except (HTTPException, KirakException):
                raise
            except Exception:
                kirak.logger.error(f"Bulk update query failed for model {model_name}", exc_info=True, extra={"model": model_name})
                raise DatabaseError("bulk_update", model_name)

            if batched:
                pending_records.extend(valid_records)
                continue

            # Not-found check for this chunk (inline so valid_records can be GC'd after)
            chunk_updated_set = set(chunk_updated_ids)
            for record in valid_records:
                if record["id"] not in chunk_updated_set:
                    total_failed_records.append({
                        "record": record["original_record"],
                        "error": "Record not found or no changes made"
                    })

            updated_ids.extend(chunk_updated_ids)
            # chunk + valid_records + chunk_updated_ids go out of scope here -> garbage collected

        if pending_updates:
            try:
                cursors = await conn.batch(pending_updates)
            except Exception:
                kirak.logger.error(f"Bulk update query failed for model {model_name}", exc_info=True, extra={"model": model_name})
                raise DatabaseError("bulk_update", model_name)
            for cur in cursors:
                total_affected += cur.rowcount
                updated_ids.extend(row["id"] for row in await cur.fetchall())
            updated_set = set(updated_ids)
            for record in pending_records:
                if record["id"] not in updated_set:
                    total_failed_records.append({
                        "record": record["original_record"],
                        "error": "Record not found or no changes made"
                    })

    if total_affected == 0 and total_failed_records:
        raise ValidationError("No valid records to update",
                              details={"failed_records": total_failed_records})

    message = f"Bulk update completed: {total_affected}/{len(bulk_data)} records updated"

    await invalidate_after_write(kirak, injected_conn, model_name)

    return ModelSerializer.format_api_response(
        data={
            "updated_count": total_affected,
            "updated_ids": updated_ids,
            "failed_count": len(total_failed_records),
            "failed_records": total_failed_records,
            "total_attempted": len(bulk_data)
        },
        status=200,
        message=message,
    )


# A user's role and active flag are audited when a write changes them. The read before the
# write covers the users it may touch, up to the default max_limit; complete says whether it hit that.
_USER_STATE_EVENTS = {"role": "auth.role_changed", "is_active": "auth.account_activation_changed"}
_USER_STATE_READ_LIMIT = 1000


def _sets_user_state(data: Any) -> bool:
    records = data if isinstance(data, list) else [data]
    return any(isinstance(r, dict) and _USER_STATE_EVENTS.keys() & r.keys() for r in records)


def _ends_access(state: Dict[str, Any]) -> bool:
    """Setting a role or deactivating ends the user's access tokens; reactivating does not,
    so a token issued right after a reactivation still works."""
    return "role" in state or state.get("is_active") is False


async def _read_user_states(kirak, where: Dict[str, Any], conn=None) -> List[Dict[str, Any]]:
    """The id, role and active flag the write's where names, read as system: the write's own rules
    decide what it may change; this only records what was there before."""
    # On the write's own connection: inside transaction() the write already holds it, so a
    # second kirak.fetch would be refused as concurrent use (and would not see the block's rows).
    params = build_params(where=where, limit=_USER_STATE_READ_LIMIT, select=["id", *_USER_STATE_EVENTS])
    result = await _fetch(kirak, "users", params, dict(SYSTEM_USER), conn=conn)
    return result.get("data") or []


def _audit_user_state(current_user: Any, before: List[Dict[str, Any]], new_by_id: Dict[Any, Dict[str, Any]],
                      written_ids: List[Any]) -> None:
    """One event per field and new value, listing the users it changed."""
    # Imported here: kirak.monitoring imports the Kirak instance, which imports this module.
    from kirak.monitoring.audit import emit_audit_event
    actor = (current_user or {}).get("user_id")
    complete = len(before) < _USER_STATE_READ_LIMIT
    changed: Dict[str, Dict[Any, List[Any]]] = {}
    for row in before:
        if row["id"] not in written_ids:
            continue
        for field, new in new_by_id.get(row["id"], {}).items():
            if row.get(field) != new:
                changed.setdefault(field, {}).setdefault(new, []).append(row["id"])
    for field, by_value in changed.items():
        for value, user_ids in by_value.items():
            emit_audit_event(_USER_STATE_EVENTS[field], actor_id=str(actor) if actor is not None else None,
                             metadata={field: value, "user_ids": user_ids, "complete": complete})


async def _update(kirak, model_name: str, params: dict | None = None, current_user: Any = None, conn=None) -> Dict[str, Any]:
    """Update existing records. A write to a user's role or active flag is audited with the users it
    changed."""
    if model_name != "users" or not params or not _sets_user_state(params.get("data")):
        return await _write_update(kirak, model_name, params, current_user, conn)
    data = params["data"]
    if isinstance(data, list):
        new_by_id = {r["id"]: {f: r[f] for f in _USER_STATE_EVENTS if f in r} for r in data if "id" in r}
        where = {"id__in": list(new_by_id)}
    else:
        new_by_id = None
        where = params.get("where") or {}
    before = await _read_user_states(kirak, where, conn)
    result = await _write_update(kirak, model_name, params, current_user, conn)
    if new_by_id is None:
        written_ids = [row["id"] for row in before] if result["data"].get("updated_count") else []
        new_by_id = {row["id"]: {f: data[f] for f in _USER_STATE_EVENTS if f in data} for row in before}
    else:
        written_ids = result["data"].get("updated_ids") or []
    _audit_user_state(current_user, before, new_by_id, written_ids)
    ended = [uid for uid in written_ids if _ends_access(new_by_id.get(uid, {}))]
    if ended and kirak.auth is not None:
        # Imported here: kirak.auth imports the core, which imports this module.
        from kirak.auth.utils.token_revocation import forget_cached_api_keys, revoke_access_tokens
        await revoke_access_tokens(kirak.auth, ended)
        # The cached API key entries do not record activity, so a deactivated user's keys would
        # keep working until their 60 seconds run out.
        for user_id in ended:
            if new_by_id.get(user_id, {}).get("is_active") is False:
                await forget_cached_api_keys(kirak.auth, user_id)
                await _end_connected_apps(kirak, user_id, conn)
    return result


async def _end_connected_apps(kirak, user_id: Any, conn=None) -> None:
    """End a deactivated user's OAuth connections, so reactivating the account does not bring
    them back. On the write's own connection: a second one would wait for its lock on SQLite."""
    # Imported here: kirak.auth imports the core, which imports this module.
    from kirak.auth.utils.connected_apps import connection_rows
    from .destroy import _destroy
    for model, where in connection_rows(user_id):
        if model in kirak.models:
            await _destroy(kirak, model, build_params(where=where), dict(SYSTEM_USER), conn=conn)


async def _write_update(kirak, model_name: str, params: dict | None = None, current_user: Any = None, conn=None) -> Dict[str, Any]:
    """Update existing records with write role validation - supports single and bulk updates"""

    kirak.logger.debug(f"[UPDATE] Model: {model_name}, Params {payload_shape(params)}")

    try:
        params = crud_params("update", params)
        update_data = params.get("data") or {}

        # A list of records is a bulk update: each record names its row by id.
        if isinstance(update_data, list):
            if not update_data:
                raise ValidationError("No data provided for bulk update")
            if params["where"]:
                raise ValidationError("A bulk update takes no 'where': each record carries its id")

            # Handle bulk update
            batch_size = params.get("batch_size") if params else None
            chunk_size = params.get("chunk_size") if params else None
            return await _bulk_update(kirak, model_name, update_data, current_user, batch_size, chunk_size, conn=conn)

        # Continue with existing single update logic
        role = current_user['role']

        # Get model configuration
        model_config = ModelManager.get_model_config(kirak.models, model_name)
        if not model_config:
            raise NotFoundError(f"Model {model_name} not found")

        # Get dialect first (needed for access check placeholder generation)
        dialect = kirak.db.dialect if hasattr(kirak.db, 'dialect') else None

        # Access check (three-path: access / auth / dev)
        # RLS is resolved after SET clause so we pass a sentinel -- re-called below with correct index
        allowed, _rls, _rls_p, _rls_i = AccessPolicyEngine.check_and_get_rls(
            model_config, "update", current_user, dialect, 0
        )
        if not allowed:
            raise PermissionDenied(f"Role {role} not authorized to update {model_name}")
        refuse_tenant_change(model_config, "update", current_user, update_data)

        # Get allowed write fields for this role
        allowed_write_fields = ModelManager.writable_fields(model_config, role)
        if not allowed_write_fields:
            raise PermissionDenied(f"No writable fields for role {role}")

        # Get readable fields for WHERE clause validation
        allowed_read_fields = ModelManager.get_allowed_fields_for_role(model_config, role, "read")

        def get_placeholder(index: int) -> str:
            if dialect:
                return dialect.placeholder(index)
            return "%s"

        # Captured before the `as conn` rebind below -- see _bulk_update's comment.
        injected_conn = conn
        # The rows the new-values check reads must not change before the write. Without
        # transactions the check is a condition of the UPDATE instead.
        guarded = lacks_transactions(dialect)
        checked = needs_transaction(model_config, "update", current_user, update_data)
        ctx = txn_ctx if checked and not guarded else conn_ctx

        async with ctx(kirak, conn) as conn:
            async with conn.cursor() as cur:

                where_filters = params["where"]
                refuse_unknown_filters(model_config, where_filters)

                if not update_data:
                    raise ValidationError("No data provided for update")

                if not where_filters:
                    raise ValidationError("Update operation requires 'where' filters for safety")
                ModelManager.require_readable(model_config, role, [parse_field_operator(k)[0] for k in where_filters])

                table_name = model_config.get("table", model_name)

                # Validate and prepare update fields
                validated_data = {}
                for field_name, value in update_data.items():
                    if field_name in allowed_write_fields:
                        try:
                            validated_field, validated_value = ModelValidator.validate_field_value(
                                model_config, field_name, value, action="update"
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

                if not validated_data:
                    raise PermissionDenied("No valid fields to update")
                AccessPolicyEngine.check_owner_fields(model_config, "update", current_user, validated_data)
                # A row moved under a parent stays in the parent's tenant: rows of other tenants are left out.
                tenant_pin = await update_tenant_pin(kirak, conn, model_config, current_user, validated_data)

                # Add system fields (like updated_at)
                validated_data = ModelManager.add_system_fields(model_config, validated_data, action="update")

                ModelSerializer.encode_json_columns(model_config, validated_data)

                # Build SET clause with proper placeholders
                qi = dialect.quote_identifier if dialect else lambda n: '"' + n.replace('"', '""') + '"'
                qt = qi(table_name)
                set_clauses = []
                set_params = []
                param_index = 0

                for field_name, value in validated_data.items():
                    ph = get_placeholder(param_index)
                    set_clauses.append(f"{qi(field_name)} = {ph}")
                    set_params.append(value)
                    param_index += 1

                set_clause = ", ".join(set_clauses)

                def build_where(param_index: int):
                    # Resolve RLS with the param_index that follows the SET clause
                    _allowed, rls_fragment, rls_params, param_index = AccessPolicyEngine.check_and_get_rls(
                        model_config, "update", current_user, dialect, param_index
                    )

                    # Build WHERE clause with proper placeholders
                    where_clauses = []
                    where_params = []

                    # RLS WHERE fragment always goes first in the WHERE clause
                    if rls_fragment is not None:
                        where_clauses.append(f"({rls_fragment})")
                        where_params.extend(rls_params)
                    if tenant_pin is not None:
                        where_clauses.append(f"{qi(tenant_pin[0])} = {get_placeholder(param_index)}")
                        where_params.append(tenant_pin[1])
                        param_index += 1

                    # The row condition is not a filter: without one of the caller's own, the write
                    # would reach every row it may change (an unknown filter key is dropped below).
                    own_filters_start = len(where_clauses)
                    for key, value in where_filters.items():
                        field_name, operator = parse_field_operator(key)
                        if field_name in allowed_read_fields:
                            condition, param_values, param_index = build_condition(
                                field_name, operator, coerce_filter_value(model_config, field_name, operator, value), dialect, param_index
                            )
                            where_clauses.append(condition)
                            where_params.extend(param_values)
                        else:
                            kirak.logger.warning(f"Field {field_name} not readable for WHERE clause, skipping")

                    if len(where_clauses) == own_filters_start:
                        raise ValidationError("No valid WHERE conditions provided")

                    where_clause = " AND ".join(where_clauses)

                    # Add soft delete filter to WHERE (only update non-deleted records)
                    if model_config.get("soft_delete", False):
                        where_clause += " AND deleted_at IS NULL"
                    return where_clause, where_params

                where_clause, where_params = build_where(param_index)
                guard, guard_params = "", []
                if guarded:
                    guard_start = param_index + len(where_params)
                    guard, guard_params = changed_rows_guard(
                        model_config, "update", current_user, validated_data, dialect, table_name,
                        *build_where(guard_start), guard_start)
                elif needs_transaction(model_config, "update", current_user, validated_data):
                    # Placeholders numbered from the first: the check runs on its own.
                    await check_changed_rows(cur, model_config, model_name, table_name, "update", current_user,
                                             validated_data, dialect, *build_where(0))

                # Build final UPDATE query
                sql_query = f"UPDATE {qt} SET {set_clause} WHERE {where_clause}"
                if guard:
                    sql_query += f" AND {guard}"
                query_params = set_params + where_params + guard_params

                # The ids of the rows the UPDATE changes, by its own WHERE (row rule included):
                # RETURNING where the database has it. MySQL reads them first; FOR UPDATE keeps
                # them unchanged until the write inside a caller's transaction. A filter on the
                # id alone needs no read: the affected row count says whether that row changed.
                returning = bool(dialect and dialect.supports_returning)
                single_id = _single_id_filter(model_config, where_filters)
                if returning:
                    sql_query += " RETURNING id"
                elif single_id is None:
                    lock = dialect.lock_rows() if dialect else ""
                    await cur.execute(f"SELECT id FROM {qt} WHERE {where_clause} {lock}", tuple(where_params))
                    updated_ids = [row["id"] for row in await cur.fetchall()]

                await cur.execute(sql_query, tuple(query_params))
                affected_rows = cur.rowcount
                if returning:
                    updated_ids = [row["id"] for row in await cur.fetchall()]
                elif single_id is not None:
                    updated_ids = [single_id] if affected_rows else []
                if guard and not affected_rows:
                    # Raises when the guard, not the filter, kept every row unchanged
                    await check_changed_rows(cur, model_config, model_name, table_name, "update", current_user,
                                             validated_data, dialect, *build_where(0))

                if affected_rows == 1:
                    kirak.logger.debug(f"Updated record ID: {updated_ids}")
                    last_updated_id = updated_ids[0] if updated_ids else None
                else:
                    kirak.logger.debug(f"Updated record IDs: {updated_ids}")
                    last_updated_id = updated_ids

                if affected_rows:
                    await invalidate_after_write(kirak, injected_conn, model_name)
                    return ModelSerializer.format_api_response(
                        data={"updated_count": affected_rows, "id": last_updated_id },
                        status=200,
                        message=f"Updated {affected_rows} {model_name} record(s)",
                    )
                else:
                    return ModelSerializer.format_api_response(
                        data={"updated_count": 0, "id": last_updated_id },
                        status=200,
                        message="Not Updated",
                    )

    except ValueError as e:
        # Validation errors are safe to show to users
        kirak.logger.warning(f"Validation error in _update: {e}")
        raise ValidationError(str(e))
    except PermissionError as e:
        # Permission errors are safe to show to users
        kirak.logger.warning(f"Permission error in _update: {e}")
        raise PermissionDenied(str(e))
    except (HTTPException, KirakException):
        # Preserve HTTPException with proper status codes (404, 403, etc.)
        raise
    except DatabaseIntegrityError as e:
        # The database's UNIQUE constraint is the uniqueness check (no read before the write).
        raise ValidationError(constraint_violation_message(
            model_config, model_config.get("table", model_name), e, update_data)) from None
    except Exception as e:
        # Log full error details privately
        kirak.logger.error(f"Database error in _update for model {model_name}", exc_info=True, extra={"model": model_name})
        # Raise sanitized error (prevents exposing database schema/internals)
        raise DatabaseError("update", model_name)

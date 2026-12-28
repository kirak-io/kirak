# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.

from fastapi import HTTPException
from typing import Any, Dict, List, Optional
from ..redact import payload_shape
from ..utils.model_manager import ModelManager
from ..utils.serializer import ModelSerializer
from ..utils.validators import CONSTRAINT_MESSAGE, ModelValidator, constraint_violation_message, unique_key_message
from ..utils.db_conn import conn_ctx, lacks_transactions, txn_ctx
from ..utils.query_cache import invalidate_after_write
from ..exceptions import KirakException, ValidationError, PermissionDenied, NotFoundError, DatabaseError
from ..database.exceptions import IntegrityError as DatabaseIntegrityError
from ..access import AccessPolicyEngine
from ..access_levels import SYSTEM_ROLE
from ..utils.row_check import changed_rows_guard, check_changed_rows, check_new_row, needs_transaction
from ..utils.ids import is_uuid_id, new_id
from ..utils.route_parameters import crud_params
from ..utils.tenant_rows import is_tenant_table, resolve_create_tenants

async def _upsert(kirak, model_name: str, params: dict | None = None, current_user: Any = None, conn=None) -> Dict[str, Any]:
    """Insert the row "where" names, or update it when it exists: one atomic INSERT ... ON
    CONFLICT on the key's columns. "where" is the row's key (conflict_key), "data" the other
    fields; an insert writes both, an update writes "data"."""
    kirak.logger.debug(f"[UPSERT] Model: {model_name}, Params {payload_shape(params)}")

    try:
        role = current_user['role']

        # Get model configuration
        model_config = ModelManager.get_model_config(kirak.models, model_name)
        if not model_config:
            raise NotFoundError(f"Model {model_name} not found")

        # Access check + RLS
        dialect = kirak.db.dialect if hasattr(kirak.db, 'dialect') else None
        allowed, _rls, _rls_p, _rls_i = AccessPolicyEngine.check_and_get_rls(
            model_config, "upsert", current_user, dialect, 0
        )
        if not allowed:
            raise PermissionDenied(f"Role {role} not authorized to upsert {model_name}")
        if is_tenant_table(model_config) and role != SYSTEM_ROLE:
            # Its insert would make a tenant without the creator's membership.
            raise ValidationError(f"Upsert on {model_name} is not supported: create the tenant instead")

        params = crud_params("upsert", params)
        data = params.get("data") or {}
        if not isinstance(data, dict):
            raise ValidationError("Upsert 'data' must be one record")
        if not data:
            raise ValidationError("No data provided for upsert")

        # Step 1: The conflict key the caller names
        existence_check = conflict_key(model_config, params["where"], role)
        repeated = sorted(set(existence_check) & set(data))
        if repeated:
            raise ValidationError(f"'{repeated[0]}' is the upsert key in 'where'; leave it out of 'data'",
                                  field=repeated[0])
        data = {**existence_check, **data}

        # Step 2: Validate submitted data fields
        fields_config = model_config.get("schema", {})
        validated_data: Dict[str, Any] = {}
        for field_name, value in data.items():
            if field_name not in fields_config:
                # The implicit primary key is not declared in the schema.
                if field_name in existence_check:
                    validated_data[field_name] = value
                continue
            try:
                _, validated_value = ModelValidator.validate_field_value(model_config, field_name, value, "create")
                validated_data[field_name] = validated_value
            except ValueError as exc:
                raise ValidationError(str(exc))

        # The tenant of the insert case, as create gives it; tenant_chosen when the caller named none
        # and no parent gave one.
        tenant_chosen = (await resolve_create_tenants(kirak, conn, model_name, model_config, current_user,
                                                      [validated_data]))[0]

        # Step 3: Inject ownership fields with strict override (no setdefault --
        #          a user cannot supply a different owner than themselves)
        ownership_fields = AccessPolicyEngine.extract_create_fields(model_config, "create", current_user)
        # A simple equality condition ("team_id = {team_id}") is pinned by injecting the
        # claim's value with no DB round trip; a caller whose token lacks that claim must be
        # refused here too, or an upsert that ends up inserting writes that column NULL
        # instead of failing closed like every other row-rule path -- unless the
        # model's own fetch/search rule already makes a NULL owner reachable on purpose (e.g.
        # a guest's conversation, `fetch: "user_id = {user_id} OR user_id IS NULL"`): that is
        # a deliberate shared row, not an orphan, and allows_null_owner() tells the two apart.
        # This is the insert side only -- a conflict that updates an existing row is covered
        # below by check_owner_fields/check_changed_rows under the upsert rule.
        missing_claims = [
            field for field, val in ownership_fields.items()
            if val is None and not AccessPolicyEngine.allows_null_owner(model_config, field, role)
        ]
        if missing_claims:
            raise PermissionDenied(
                f"Cannot upsert {model_name}: the '{missing_claims[0]}' row-rule claim is "
                f"missing from your token"
            )
        for field, val in ownership_fields.items():
            if field in validated_data and validated_data[field] != val:
                raise PermissionDenied(f"Cannot override '{field}': restricted by access policy")
            validated_data[field] = val
        # The update path writes the same values: the upsert rule's own owner field must hold too.
        AccessPolicyEngine.check_owner_fields(model_config, "upsert", current_user, validated_data)

        # The database checks NOT NULL on the proposed row before resolving the conflict,
        # so a missing required field fails the insert and the update case alike.
        missing = ModelValidator.missing_required_fields(model_config, validated_data)
        if missing:
            raise ValidationError(f"Missing required field(s): {', '.join(missing)}")

        # Step 4: Split columns into conflict columns and update-only columns
        conflict_col_set = set(existence_check.keys())
        all_columns = list(validated_data.keys())
        conflict_columns = [c for c in all_columns if c in conflict_col_set]
        update_columns = [c for c in all_columns if c not in conflict_col_set]

        # A row's tenant is set when it is created: the update case never writes it. A tenant the
        # caller named, or took from a parent, must be the conflicting row's (tenant_pin).
        insert_only_columns, tenant_pin = [], None
        tenant_scope = AccessPolicyEngine.tenant_scope(model_config, "upsert", current_user)
        if tenant_scope is not None and tenant_scope[0] in update_columns:
            update_columns.remove(tenant_scope[0])
            insert_only_columns = [tenant_scope[0]]
            if not tenant_chosen:
                tenant_pin = validated_data[tenant_scope[0]]

        # Gate update columns by write permission to prevent field-write bypass
        allowed_write_fields = ModelManager.writable_fields(model_config, role)
        refused = [c for c in update_columns
                   if c not in allowed_write_fields and ModelManager.write_error(model_config, c)]
        if refused:
            raise ValidationError(ModelManager.write_error(model_config, refused[0]), field=refused[0])
        update_columns = [c for c in update_columns if c in allowed_write_fields]

        if not update_columns:
            raise PermissionDenied("No writable fields to update for this role")

        # A UUID id is made here, as create makes it: the insert case needs one, the update case
        # keeps the row's own.
        if is_uuid_id(model_config) and "id" not in conflict_col_set:
            validated_data["id"] = new_id(model_config)
            insert_only_columns.append("id")

        # Rebuild all_columns after write-permission filtering
        all_columns = conflict_columns + update_columns + insert_only_columns

        # json and multiselect values are written as JSON text, as create and update write them;
        # the MySQL driver cannot bind a list at all.
        ModelSerializer.encode_json_columns(model_config, validated_data)

        # Step 5: Build and execute native atomic upsert (no race condition)
        table_name = model_config.get("table", model_name)
        param_values = [validated_data[col] for col in all_columns]

        qi = dialect.quote_identifier if dialect else lambda n: '"' + n.replace('"', '""') + '"'
        qt = qi(table_name)
        conflict_where_parts = [
            f"{qi(col)} = {dialect.placeholder(i) if dialect else '%s'}"
            for i, col in enumerate(conflict_columns)
        ]
        conflict_where = " AND ".join(conflict_where_parts)
        conflict_values = [validated_data[col] for col in conflict_columns]

        # The row rule's placeholders follow the INSERT's values (MySQL's are positional).
        _, rls_fragment, rls_params, _ = AccessPolicyEngine.check_and_get_rls(
            model_config, "upsert", current_user, dialect, len(all_columns)
        )
        if tenant_pin is not None:
            placeholder = dialect.placeholder(len(all_columns) + len(rls_params)) if dialect else '%s'
            rls_fragment = f"({rls_fragment}) AND {qi(tenant_scope[0])} = {placeholder}"
            rls_params = rls_params + [tenant_pin]

        if dialect:
            sql = dialect.upsert_query(table_name, all_columns, conflict_columns, update_columns)
        else:
            # Fallback MySQL-style (dialect should always be present in practice)
            cols_str = ", ".join(qi(c) for c in all_columns)
            phs = ", ".join(["%s"] * len(all_columns))
            update_str = ", ".join(f"{qi(col)} = VALUES({qi(col)})" for col in update_columns)
            sql = (
                f"INSERT INTO {qt} ({cols_str}) VALUES ({phs}) "
                f"ON DUPLICATE KEY UPDATE {update_str}"
            )

        # Captured before the `as conn` rebind below -- conn is only None here
        # if the caller (REST) never injected one; invalidate_after_write needs
        # that original None-ness, not the acquired connection object.
        injected_conn = conn
        update_values = {col: validated_data[col] for col in update_columns}
        # The conflicting row the new-values check reads must not change before the write.
        # Without transactions the check is a condition of the DO UPDATE instead.
        guarded = lacks_transactions(dialect)
        live_only = bool(model_config.get("soft_delete"))
        checked = needs_transaction(model_config, "upsert", current_user, update_values)
        ctx = txn_ctx if checked and not guarded else conn_ctx

        async with ctx(kirak, conn) as conn:
            async with conn.cursor() as cur:
                # The insert case under the create rule; the update case under the upsert rule.
                await check_new_row(cur, model_config, model_name, table_name, "create", current_user,
                                    validated_data, dialect)
                guard, guard_params = "", []
                if guarded:
                    guard_start = len(all_columns) + len(rls_params)
                    guard_where = " AND ".join(
                        f"{qi(col)} = {dialect.placeholder(guard_start + i)}" for i, col in enumerate(conflict_columns))
                    guard, guard_params = changed_rows_guard(
                        model_config, "upsert", current_user, update_values, dialect, table_name,
                        guard_where, conflict_values, guard_start)
                else:
                    await check_changed_rows(cur, model_config, model_name, table_name, "upsert", current_user,
                                             update_values, dialect, conflict_where, conflict_values)
                if dialect and dialect.supports_returning:
                    record_id = await _upsert_returning(
                        cur, sql, param_values, qt, rls_fragment, rls_params, guard, guard_params, live_only)
                else:
                    await _refuse_other_key_taken(cur, model_config, qt, qi, validated_data, conflict_columns,
                                                  conflict_where, conflict_values)
                    record_id = await _upsert_mysql(
                        cur, sql, param_values, qt, qi, conflict_where, conflict_values,
                        rls_fragment, rls_params, is_uuid_id(model_config), live_only)
                if record_id is None:
                    if live_only and await _tombstone_exists(cur, qt, conflict_where, conflict_values):
                        raise ValidationError(_duplicate_message(model_config, conflict_columns, validated_data))
                    if guard:
                        # Raises the new-values refusal when that is why the row was left as it was
                        await check_changed_rows(cur, model_config, model_name, table_name, "upsert", current_user,
                                                 update_values, dialect, conflict_where, conflict_values)
                    raise PermissionDenied(f"Role {role} not authorized to upsert this {model_name} record")

        await invalidate_after_write(kirak, injected_conn, model_name)

        return ModelSerializer.format_api_response(
            data={"id": record_id},
            status=200,
            message=f"Upserted {model_name} record",
        )

    except ValueError as e:
        # Validation errors are safe to show to users
        kirak.logger.warning(f"Validation error in _upsert: {e}")
        raise ValidationError(str(e))
    except PermissionError as e:
        # Permission errors are safe to show to users
        kirak.logger.warning(f"Permission error in _upsert: {e}")
        raise PermissionDenied(str(e))
    except (HTTPException, KirakException):
        # Preserve HTTPException with proper status codes (404, 403, etc.)
        raise
    except DatabaseIntegrityError as e:
        # A unique field or index other than the upsert's key already has the values.
        raise ValidationError(constraint_violation_message(
            model_config, model_config.get("table", model_name), e, validated_data)) from None
    except Exception as e:
        # Log full error details privately
        kirak.logger.error(f"Database error in _upsert for model {model_name}", exc_info=True, extra={"model": model_name})
        # Raise sanitized error (prevents exposing database schema/internals)
        raise DatabaseError("upsert", model_name)

async def _tombstone_exists(cur, qt: str, conflict_where: str, conflict_values: list) -> bool:
    """True when the key belongs to a soft-deleted row. An upsert never updates one."""
    await cur.execute(f"SELECT 1 FROM {qt} WHERE {conflict_where} AND deleted_at IS NOT NULL LIMIT 1",
                      tuple(conflict_values))
    return await cur.fetchone() is not None


def _duplicate_message(model_config: Dict[str, Any], conflict_columns: List[str], data: Dict[str, Any]) -> str:
    """The error create gives for a key that already exists, so a tombstone looks the same."""
    return unique_key_message(model_config, conflict_columns, data) or CONSTRAINT_MESSAGE


async def _upsert_returning(cur, sql: str, params: list, qt: str, rls_fragment, rls_params: list,
                            guard: str = "", guard_params: Optional[list] = None, live_only: bool = False):
    """PostgreSQL / SQLite: one statement. The row rule is the DO UPDATE's condition, so a
    conflicting row the caller may not change is left as it is and no id comes back (None).
    It is checked in a subquery: unqualified, its columns would be ambiguous with EXCLUDED.
    guard (no transactions, row_check.changed_rows_guard) is a further condition of the same kind.
    live_only keeps a soft-deleted row out of the update."""
    conditions = []
    if rls_fragment:
        conditions.append(f"EXISTS (SELECT 1 FROM {qt} AS kirak_row"
                          f" WHERE kirak_row.id = {qt}.id AND ({rls_fragment}))")
        params = params + rls_params
    if live_only:
        conditions.append(f"{qt}.deleted_at IS NULL")
    if guard:
        conditions.append(guard)
        params = params + guard_params
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    await cur.execute(sql + " RETURNING id", tuple(params))
    row = await cur.fetchone()
    return row["id"] if row else None


async def _refuse_other_key_taken(cur, model_config: Dict[str, Any], qt: str, qi, data: Dict[str, Any],
                                  conflict_columns: List[str], conflict_where: str, conflict_values: list) -> None:
    """MySQL: ON DUPLICATE KEY UPDATE fires on a conflict with any unique key, not only the
    upsert's, so values another row holds in a different unique key would update that row.
    Refused as PostgreSQL and SQLite refuse them: 400, naming the key. Soft-deleted
    rows count, as the unique index counts them."""
    # [1:]: past the primary key, which is the conflict key or an id made for this insert.
    for key in _key_columns(model_config)[1:]:
        if key == frozenset(conflict_columns) or not key <= data.keys():
            continue
        if any(data[column] is None for column in key):
            continue  # NULLs never conflict in a unique index
        columns = sorted(key)
        key_where = " AND ".join(f"{qi(column)} = %s" for column in columns)
        await cur.execute(f"SELECT 1 FROM {qt} WHERE {key_where} AND NOT ({conflict_where}) LIMIT 1",
                          tuple([data[column] for column in columns] + conflict_values))
        if await cur.fetchone() is not None:
            raise ValidationError(_duplicate_message(model_config, columns, data))


async def _upsert_mysql(cur, sql: str, params: list, qt: str, qi, conflict_where: str,
                        conflict_values: list, rls_fragment, rls_params: list, is_uuid_pk: bool,
                        live_only: bool = False):
    """MySQL: ON DUPLICATE KEY UPDATE takes no condition, so a row rule is checked by one read
    first (None when a conflicting row fails it). LAST_INSERT_ID(id) makes the driver report
    the existing row's id on the update path too, so an integer id needs no read back."""
    if live_only and await _tombstone_exists(cur, qt, conflict_where, conflict_values):
        return None
    if rls_fragment:
        await cur.execute(
            f"SELECT CASE WHEN ({rls_fragment}) THEN 1 ELSE 0 END AS allowed FROM {qt}"
            f" WHERE {conflict_where} LIMIT 1",
            tuple(rls_params + conflict_values),
        )
        existing = await cur.fetchone()
        if existing and not existing["allowed"]:
            return None
    if is_uuid_pk:
        await cur.execute(sql, tuple(params))
        await cur.execute(f"SELECT id FROM {qt} WHERE {conflict_where}", tuple(conflict_values))
        row = await cur.fetchone()
        return row["id"] if row else None
    marker = "ON DUPLICATE KEY UPDATE "
    sql = sql.replace(marker, f"{marker}{qi('id')} = LAST_INSERT_ID({qi('id')}), ", 1)
    await cur.execute(sql, tuple(params))
    return cur.lastrowid


def _key_columns(model_config: Dict[str, Any]) -> List[frozenset]:
    """The column sets that identify one row: the primary key, each unique field, and each
    unique index."""
    fields_config = model_config.get("schema", {})
    pk = [name for name, cfg in fields_config.items() if cfg.get("primary_key")]
    keys = [frozenset(pk or ["id"])]
    keys.extend(frozenset([name]) for name, cfg in fields_config.items() if cfg.get("unique"))
    keys.extend(frozenset(entry["columns"]) for entry in model_config.get("indexes") or []
                if entry.get("unique") and entry.get("columns"))
    return keys


def conflict_key(model_config: Dict[str, Any], where: Dict[str, Any], role: str) -> Dict[str, Any]:
    """where checked as an upsert key: equality on exactly the primary key, one unique field, or
    the columns of one unique index, each readable by the role and not null. The database
    resolves the conflict on that one constraint, so any other set of columns is refused."""
    if not where:
        raise ValidationError("Upsert requires 'where': the primary key or unique field(s) of the row")
    operators = sorted(k for k in where if "__" in k)
    if operators:
        raise ValidationError(f"Upsert 'where' takes equality only: {operators[0]}", field=operators[0])
    nulls = sorted(k for k, v in where.items() if v is None)
    if nulls:
        raise ValidationError(f"Upsert key '{nulls[0]}' cannot be null", field=nulls[0])
    if frozenset(where) not in _key_columns(model_config):
        raise ValidationError(
            f"Upsert 'where' must name the primary key, one unique field, or one unique index; "
            f"got: {', '.join(sorted(where))}"
        )
    ModelManager.require_readable(model_config, role, list(where))
    return dict(where)

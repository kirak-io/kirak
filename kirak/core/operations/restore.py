# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from fastapi import HTTPException
from typing import Any, Dict, Optional
from ..redact import payload_shape
from ..utils.model_manager import ModelManager
from ..utils.validators import ModelValidator
from ..utils.serializer import ModelSerializer
from ..utils.query_builder import parse_field_operator, build_condition, coerce_filter_value, refuse_unknown_filters
from ..utils.route_parameters import crud_params
from ..utils.db_conn import conn_ctx, lacks_transactions, txn_ctx
from ..utils.query_cache import invalidate_after_write
from ..exceptions import KirakException, ValidationError, PermissionDenied, NotFoundError, DatabaseError
from ..access import AccessPolicyEngine
from ..utils.row_check import changed_rows_guard, check_changed_rows, needs_transaction
from ..utils.tenant_rows import refuse_tenant_change, update_tenant_pin

async def _restore(kirak, model_name: str, params: dict | None = None, current_user: Any = None, conn=None) -> Dict[str, Any]:
    """Enhanced restore function using your existing kirak utilities"""
    kirak.logger.debug(f"[RESTORE] Model: {model_name}, Raw Params {payload_shape(params)}")

    try:
        role = current_user['role']

        # Parse parameters using the new utility (INTEGRATES WITH YOUR PATTERN)
        parsed_params = crud_params("restore", params)
        parsed_params["data"] = parsed_params.get("data") or {}
        kirak.logger.debug(f"[RESTORE] Parsed Params {payload_shape(parsed_params)}")

        # Get model configuration (YOUR EXISTING UTILITY)
        model_config = ModelManager.get_model_config(kirak.models, model_name)
        if not model_config:
            raise NotFoundError(f"Model {model_name} not found")
        if not model_config.get("soft_delete", False):
            raise PermissionDenied(f"Soft delete not enabled for {model_name}")

        kirak.logger.debug(f"[RESTORE] Model config found: {model_config.get('schema', {}).keys()}")

        # Get allowed fields
        allowed_write_fields = ModelManager.get_allowed_fields_for_role(model_config, role, "write")
        allowed_read_fields = ModelManager.get_allowed_fields_for_role(model_config, role, "read")

        kirak.logger.debug(f"[RESTORE] Allowed write fields: {allowed_write_fields}")
        kirak.logger.debug(f"[RESTORE] Allowed read fields: {allowed_read_fields}")

        # Get dialect for database-agnostic query building
        dialect = kirak.db.dialect if hasattr(kirak.db, 'dialect') else None

        # Access check + RLS resolution (three-path: access / auth / dev)
        # Restore is treated as a write operation -- check "restore" key in access/auth
        allowed, rls_fragment, rls_params, rls_end_index = AccessPolicyEngine.check_and_get_rls(
            model_config, "restore", current_user, dialect, 0
        )
        if not allowed:
            raise PermissionDenied(f"Role {role} not authorized to restore {model_name}")
        refuse_tenant_change(model_config, "restore", current_user, parsed_params["data"])

        def get_placeholder(index: int) -> str:
            if dialect:
                return dialect.placeholder(index)
            return "%s"

        # Captured before the `as conn` rebind below -- conn is only None here
        # if the caller (REST) never injected one; invalidate_after_write needs
        # that original None-ness, not the acquired connection object.
        injected_conn = conn
        # The rows the new-values check reads must not change before the write. Without
        # transactions the check is a condition of the UPDATE instead.
        writes = {"deleted_at": None, **parsed_params.get("data", {})}
        guarded = lacks_transactions(dialect)
        checked = needs_transaction(model_config, "restore", current_user, writes)
        ctx = txn_ctx if checked and not guarded else conn_ctx

        async with ctx(kirak, conn) as conn:
            async with conn.cursor() as cur:

                # Extract structured parameters
                restore_data = parsed_params.get("data", {})
                where_filters = parsed_params["where"]
                refuse_unknown_filters(model_config, where_filters)

                if not where_filters:
                    raise ValidationError("Restore operation requires 'where' filters for safety")
                ModelManager.require_readable(model_config, role, [parse_field_operator(k)[0] for k in where_filters])

                table_name = model_config.get("table", model_name)

                # Validate fields (YOUR EXISTING VALIDATOR)
                validated_data = {}
                for field_name, value in restore_data.items():
                    if field_name in allowed_write_fields:
                        try:
                            validated_field, validated_value = ModelValidator.validate_field_value(
                                model_config, field_name, value, action="restore"
                            )
                            validated_data[validated_field] = validated_value
                        except ValueError as e:
                            field_config = model_config.get("schema", {}).get(field_name, {})
                            label = field_config.get("label", field_name)
                            raise ValidationError(f"Validation failed for {label}: {str(e)}")

                if restore_data and not validated_data:
                    raise ValidationError("No valid fields to restore")
                AccessPolicyEngine.check_owner_fields(model_config, "restore", current_user, validated_data)
                # A row restored under a parent stays in the parent's tenant, as on update.
                tenant_pin = await update_tenant_pin(kirak, conn, model_config, current_user, validated_data)

                # Undelete; data is optional and only the fields sent change (no defaults).
                system_fields = ModelManager.add_system_fields(model_config, {"deleted_at": None}, "update")
                validated_data = {**system_fields, **validated_data}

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
                    # Resolve RLS with param_index that follows the SET clause
                    _allowed, rls_fragment_where, rls_params_where, param_index = (
                        AccessPolicyEngine.check_and_get_rls(
                            model_config, "restore", current_user, dialect, param_index
                        )
                    )

                    # Build WHERE clause
                    where_clauses = []
                    where_params = []

                    # RLS WHERE fragment always goes first
                    if rls_fragment_where is not None:
                        where_clauses.append(f"({rls_fragment_where})")
                        where_params.extend(rls_params_where)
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

                    if len(where_clauses) == own_filters_start:
                        raise ValidationError("No valid WHERE conditions provided")

                    where_clauses.append("deleted_at IS NOT NULL")
                    return " AND ".join(where_clauses), where_params

                where_clause, where_params = build_where(param_index)
                guard, guard_params = "", []
                if guarded:
                    guard_start = param_index + len(where_params)
                    guard, guard_params = changed_rows_guard(
                        model_config, "restore", current_user, validated_data, dialect, table_name,
                        *build_where(guard_start), guard_start)
                elif needs_transaction(model_config, "restore", current_user, validated_data):
                    # Placeholders numbered from the first: the check runs on its own.
                    await check_changed_rows(cur, model_config, model_name, table_name, "restore", current_user,
                                             validated_data, dialect, *build_where(0))

                # Build restore query
                sql_query = f"UPDATE {qt} SET {set_clause} WHERE {where_clause}"
                if guard:
                    sql_query += f" AND {guard}"
                query_params = set_params + where_params + guard_params

                kirak.logger.debug(f"Restore SQL: {sql_query}")

                # Execute restore
                await cur.execute(sql_query, tuple(query_params))
                affected_rows = cur.rowcount
                if guard and not affected_rows:
                    # Raises when the guard, not the filter, kept every row unchanged
                    await check_changed_rows(cur, model_config, model_name, table_name, "restore", current_user,
                                             validated_data, dialect, *build_where(0))

                if affected_rows:
                    await invalidate_after_write(kirak, injected_conn, model_name)

                # Return using your existing serializer
                return ModelSerializer.format_api_response(
                    message=f"Successfully restored {affected_rows} {model_name} record(s)",
                    data={"restored_count": affected_rows},
                    status=200,
                )

    except ValueError as e:
        # Validation errors are safe to show to users
        kirak.logger.warning(f"Validation error in _restore: {e}")
        raise ValidationError(str(e))
    except PermissionError as e:
        # Permission errors are safe to show to users
        kirak.logger.warning(f"Permission error in _restore: {e}")
        raise PermissionDenied(str(e))
    except (HTTPException, KirakException):
        # Preserve HTTPException with proper status codes (404, 403, etc.)
        raise
    except Exception as e:
        # Log full error details privately
        kirak.logger.error(f"Database error in _restore for model {model_name}", exc_info=True, extra={"model": model_name})
        # Raise sanitized error (prevents exposing database schema/internals)
        raise DatabaseError("restore", model_name)

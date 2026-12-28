# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from fastapi import HTTPException
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from ..redact import payload_shape
from ..utils.model_manager import ModelManager
from ..utils.query_builder import parse_field_operator, build_condition, coerce_filter_value, refuse_unknown_filters
from ..utils.serializer import ModelSerializer
from ..utils.route_parameters import ModelRouteParams, bulk_ids, crud_params
from ..utils.db_conn import conn_ctx, lacks_transactions, txn_ctx
from ..utils.query_cache import invalidate_after_write
from ..exceptions import KirakException, ValidationError, PermissionDenied, NotFoundError, DatabaseError
from ..access import AccessPolicyEngine


async def _bulk_delete(kirak, model_name: str, ids: List[Any], current_user: Any, chunk_size: int = None, conn=None) -> Dict[str, Any]:
    """Soft bulk delete -- sets deleted_at on multiple records by ID list."""
    kirak.logger.debug(f"[BULK_SOFT_DELETE] Model: {model_name}, IDs: {len(ids)}")

    try:
        role = current_user['role']

        model_config = ModelManager.get_model_config(kirak.models, model_name)
        if not model_config:
            raise NotFoundError(f"Model {model_name} not found")

        if not model_config.get("soft_delete", False):
            raise PermissionDenied(f"Soft delete not enabled for {model_name}")

        dialect = kirak.db.dialect if hasattr(kirak.db, 'dialect') else None
        allowed, _rls, _rls_p, _rls_i = AccessPolicyEngine.check_and_get_rls(
            model_config, "delete", current_user, dialect, 0
        )
        if not allowed:
            raise PermissionDenied(f"Role {role} not authorized to delete {model_name}")

        if not ids:
            return ModelSerializer.format_api_response(
                data={"deleted_count": 0, "total_attempted": 0},
                status=200, message="No IDs provided"
            )

        table_name      = model_config.get("table", model_name)
        dialect         = kirak.db.dialect if hasattr(kirak.db, 'dialect') else None
        effective_chunk = chunk_size or kirak.manifest.bulk_chunk_size
        if dialect and dialect.max_params:
            # The ids share the statement's parameter limit with deleted_at and the row rule's values
            effective_chunk = min(effective_chunk, dialect.max_params - 1 - len(_rls_p))
        current_time    = datetime.now(timezone.utc)
        total_deleted   = 0
        # No transactions: the UPDATEs are collected and sent in one batch() (all or none) instead
        batched         = lacks_transactions(dialect)
        pending         = []

        def get_placeholder(index: int) -> str:
            return dialect.placeholder(index) if dialect else "%s"

        # Captured before the `as conn` rebind below -- conn is only None here
        # if the caller (REST) never injected one; invalidate_after_write needs
        # that original None-ness, not the acquired connection object.
        injected_conn = conn

        async with (conn_ctx if batched else txn_ctx)(kirak, conn) as conn:
            async with conn.cursor() as cur:
                for i in range(0, len(ids), effective_chunk):
                    chunk = ids[i:i + effective_chunk]
                    # Slot 0 = deleted_at; slots 1..n = IDs; slots n+1.. = RLS params.
                    # Re-resolve per chunk so placeholder indices are contiguous.
                    rls_offset = 1 + len(chunk)
                    _, rls_frag, rls_params, _ = AccessPolicyEngine.check_and_get_rls(
                        model_config, "delete", current_user, dialect, rls_offset
                    )
                    qt = dialect.quote_identifier(table_name) if dialect else table_name
                    placeholders = ", ".join(get_placeholder(j) for j in range(1, len(chunk) + 1))
                    where = f"id IN ({placeholders}) AND deleted_at IS NULL"
                    if rls_frag:
                        # After the ids: MySQL binds %s by position, and the ids are bound first.
                        where = f"{where} AND ({rls_frag})"
                    sql = f"UPDATE {qt} SET deleted_at = {get_placeholder(0)} WHERE {where}"
                    if batched:
                        pending.append((sql, tuple([current_time] + chunk + rls_params)))
                        continue
                    await cur.execute(sql, tuple([current_time] + chunk + rls_params))
                    total_deleted += cur.rowcount
            if pending:
                total_deleted += sum(result.rowcount for result in await conn.batch(pending))

        if total_deleted:
            await invalidate_after_write(kirak, injected_conn, model_name)

        return ModelSerializer.format_api_response(
            data={"deleted_count": total_deleted, "total_attempted": len(ids)},
            status=200,
            message=f"Bulk soft deleted {total_deleted}/{len(ids)} {model_name} record(s)"
        )

    except (HTTPException, KirakException):
        raise
    except Exception as e:
        kirak.logger.error(f"Database error in _bulk_delete for model {model_name}", exc_info=True)
        raise DatabaseError("bulk_delete", model_name)


async def _delete(kirak, model_name: str, params: dict | None = None, current_user: Any = None, conn=None) -> Dict[str, Any]:
    """Soft delete function - sets deleted_at timestamp. {"where": {"id__in": [...]}} runs in chunks."""
    kirak.logger.debug(f"[SOFT_DELETE] Model: {model_name}, Params {payload_shape(params)}")

    # Route to bulk delete when ids list is provided
    ids = bulk_ids(crud_params("delete", params))
    if ids is not None:
        return await _bulk_delete(kirak, model_name, ids, current_user, params.get("chunk_size"), conn=conn)

    try:
        role = current_user['role']

        # Get model configuration
        model_config = ModelManager.get_model_config(kirak.models, model_name)
        if not model_config:
            raise NotFoundError(f"Model {model_name} not found")

        # Check if soft delete is enabled
        if not model_config.get("soft_delete", False):
            raise PermissionDenied(f"Soft delete not enabled for {model_name}")

        # Get readable fields for validation
        allowed_read_fields = ModelManager.get_allowed_fields_for_role(model_config, role, "read")

        # Get dialect for database-agnostic query building
        dialect = kirak.db.dialect if hasattr(kirak.db, 'dialect') else None

        # Access check + RLS resolution (three-path: access / auth / dev)
        allowed, rls_fragment, rls_params, rls_end_index = AccessPolicyEngine.check_and_get_rls(
            model_config, "delete", current_user, dialect, 1  # index 1: slot 0 is reserved for deleted_at
        )
        if not allowed:
            raise PermissionDenied(f"Role {role} not authorized to delete {model_name}")

        def get_placeholder(index: int) -> str:
            if dialect:
                return dialect.placeholder(index)
            return "%s"

        # Captured before the `as conn` rebind below -- see _bulk_delete's comment.
        injected_conn = conn

        async with conn_ctx(kirak, conn) as conn:
            async with conn.cursor() as cur:
                processed_params = ModelRouteParams.process_route_parameters(params, "delete")
                refuse_unknown_filters(model_config, processed_params["query"])
                query_filters = processed_params.get("query", {}) if processed_params else {}

                if not query_filters:
                    raise ValidationError("Delete operation requires query filters for safety")
                ModelManager.require_readable(model_config, role, [parse_field_operator(k)[0] for k in query_filters])

                table_name = model_config.get("table", model_name)
                qt = dialect.quote_identifier(table_name) if dialect else table_name
                current_time = datetime.now(timezone.utc)

                # Build WHERE clause for records to delete
                where_clauses = []
                query_params = []

                # Slot 0: deleted_at timestamp
                ph_timestamp = get_placeholder(0)
                query_params.append(current_time)

                # RLS WHERE fragment (uses slots starting at index 1)
                param_index = rls_end_index
                if rls_fragment is not None:
                    where_clauses.append(f"({rls_fragment})")
                    query_params.extend(rls_params)

                # Add user filter conditions
                # The row condition is not a filter: without one of the caller's own, the write
                # would reach every row it may change (an unknown filter key is dropped below).
                own_filters_start = len(where_clauses)
                for key, value in query_filters.items():
                    field_name, operator = parse_field_operator(key)

                    if field_name in allowed_read_fields:
                        condition, param_values, param_index = build_condition(
                            field_name, operator, coerce_filter_value(model_config, field_name, operator, value), dialect, param_index
                        )
                        where_clauses.append(condition)
                        query_params.extend(param_values)
                    else:
                        kirak.logger.warning(f"Field {field_name} not accessible for filtering")

                if len(where_clauses) == own_filters_start:
                    raise ValidationError("No valid filter conditions provided")

                # Only soft delete records that aren't already deleted
                where_clauses.append("deleted_at IS NULL")
                where_clause = " AND ".join(where_clauses)

                # Build soft delete query
                sql_query = f"UPDATE {qt} SET deleted_at = {ph_timestamp} WHERE {where_clause}"

                kirak.logger.debug("Soft Delete SQL: %s", sql_query)

                # Execute soft delete
                await cur.execute(sql_query, tuple(query_params))
                affected_rows = cur.rowcount

                if affected_rows:
                    await invalidate_after_write(kirak, injected_conn, model_name)
                    return ModelSerializer.format_api_response(
                        data={"deleted_count": affected_rows,},
                        status=200,
                        message=f"Soft deleted {affected_rows} {model_name} record(s) at {current_time.isoformat()}"
                    )

                else:
                    return ModelSerializer.format_api_response(
                        data={"deleted_count": 0},
                        status=200,
                        message="Not deleted"
                    )

    except ValueError as e:
        # Validation errors are safe to show to users
        kirak.logger.warning(f"Validation error in _delete: {e}")
        raise ValidationError(str(e))
    except PermissionError as e:
        # Permission errors are safe to show to users
        kirak.logger.warning(f"Permission error in _delete: {e}")
        raise PermissionDenied(str(e))
    except (HTTPException, KirakException):
        # Preserve HTTPException with proper status codes (404, 403, etc.)
        raise
    except Exception as e:
        # Log full error details privately
        kirak.logger.error(f"Database error in _delete for model {model_name}", exc_info=True, extra={"model": model_name})
        # Raise sanitized error (prevents exposing database schema/internals)
        raise DatabaseError("delete", model_name)
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from fastapi import HTTPException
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
from ..access_levels import SYSTEM_ROLE
from ..utils.tenant_rows import deletes_memberships, memberships_delete


def _refuse_soft_delete(model_config: dict, model_name: str, role: str) -> None:
    """A soft-delete model is deleted with delete(). The system role may still destroy its rows:
    erasing a user's data (auth.close_account, an app's purge_account hook) must remove them."""
    if model_config.get("soft_delete", False) and role != SYSTEM_ROLE:
        raise ValidationError(f"Model '{model_name}' has soft delete enabled. Use delete() for soft delete, or destroy on a hard-delete model.")


async def _bulk_destroy(kirak, model_name: str, ids: List[Any], current_user: Any, chunk_size: int = None, conn=None) -> Dict[str, Any]:
    """Hard bulk delete -- permanently removes multiple records by ID list."""
    kirak.logger.debug(f"[BULK_HARD_DELETE] Model: {model_name}, IDs: {len(ids)}")

    try:
        role = current_user['role']

        model_config = ModelManager.get_model_config(kirak.models, model_name)
        if not model_config:
            raise NotFoundError(f"Model {model_name} not found")

        _refuse_soft_delete(model_config, model_name, role)

        dialect = kirak.db.dialect if hasattr(kirak.db, 'dialect') else None
        allowed, _rls, _rls_p, _rls_i = AccessPolicyEngine.check_and_get_rls(
            model_config, "destroy", current_user, dialect, 0
        )
        if not allowed:
            raise PermissionDenied(f"Role {role} not authorized to permanently delete {model_name}")

        if not ids:
            return ModelSerializer.format_api_response(
                data={"deleted_count": 0, "total_attempted": 0},
                status=200, message="No IDs provided"
            )

        table_name      = model_config.get("table", model_name)
        dialect         = kirak.db.dialect if hasattr(kirak.db, 'dialect') else None
        effective_chunk = chunk_size or kirak.manifest.bulk_chunk_size
        if dialect and dialect.max_params:
            # The ids share the statement's parameter limit with the row rule's values
            effective_chunk = min(effective_chunk, dialect.max_params - len(_rls_p))
        total_deleted   = 0
        # No transactions: the DELETEs are collected and sent in one batch() (all or none) instead
        batched         = lacks_transactions(dialect)
        pending         = []
        # The indexes in pending of the DELETEs of the model's rows, whose counts are the answer
        counted         = []
        with_members    = deletes_memberships(kirak, model_config)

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
                    # Slots 0..n-1 = IDs; slots n.. = RLS params.
                    # Re-resolve per chunk so placeholder indices are contiguous.
                    rls_offset = len(chunk)
                    _, rls_frag, rls_params, _ = AccessPolicyEngine.check_and_get_rls(
                        model_config, "destroy", current_user, dialect, rls_offset
                    )
                    qt = dialect.quote_identifier(table_name) if dialect else table_name
                    placeholders = ", ".join(get_placeholder(j) for j in range(len(chunk)))
                    where = f"id IN ({placeholders})"
                    if rls_frag:
                        # After the ids: MySQL binds %s by position, and the ids are bound first.
                        where = f"{where} AND ({rls_frag})"
                    sql = f"DELETE FROM {qt} WHERE {where}"
                    # A destroyed tenant's memberships go with it, first, with the same parameters.
                    statements = [(sql, tuple(chunk) + tuple(rls_params))]
                    if with_members:
                        statements.insert(0, (memberships_delete(kirak, table_name, where), statements[0][1]))
                    if batched:
                        pending.extend(statements)
                        counted.append(len(pending) - 1)
                        continue
                    for statement, statement_params in statements:
                        await cur.execute(statement, statement_params)
                    total_deleted += cur.rowcount
            if pending:
                results = await conn.batch(pending)
                total_deleted += sum(results[index].rowcount for index in counted)

        if total_deleted:
            await invalidate_after_write(kirak, injected_conn, model_name)

        return ModelSerializer.format_api_response(
            data={"deleted_count": total_deleted, "total_attempted": len(ids)},
            status=200,
            message=f"Bulk hard deleted {total_deleted}/{len(ids)} {model_name} record(s)"
        )

    except (HTTPException, KirakException):
        raise
    except Exception as e:
        kirak.logger.error(f"Database error in _bulk_destroy for model {model_name}", exc_info=True)
        raise DatabaseError("bulk_destroy", model_name)


async def _destroy(kirak, model_name: str, params: dict | None = None, current_user: Any = None, conn=None) -> Dict[str, Any]:
    """Hard delete function - physically removes records from database. {"where": {"id__in": [...]}} runs in chunks."""
    kirak.logger.debug(f"[HARD_DELETE] Model: {model_name}, Params {payload_shape(params)}")

    # Route to bulk destroy when ids list is provided
    ids = bulk_ids(crud_params("destroy", params))
    if ids is not None:
        return await _bulk_destroy(kirak, model_name, ids, current_user, params.get("chunk_size"), conn=conn)

    try:
        role = current_user['role']

        # Get model configuration
        model_config = ModelManager.get_model_config(kirak.models, model_name)
        if not model_config:
            raise NotFoundError(f"Model {model_name} not found")

        _refuse_soft_delete(model_config, model_name, role)

        # Get readable fields for validation
        allowed_read_fields = ModelManager.get_allowed_fields_for_role(model_config, role, "read")

        # Get dialect for database-agnostic query building
        dialect = kirak.db.dialect if hasattr(kirak.db, 'dialect') else None

        # Access check + RLS resolution (three-path: access / auth / dev)
        allowed, rls_fragment, rls_params, rls_end_index = AccessPolicyEngine.check_and_get_rls(
            model_config, "destroy", current_user, dialect, 0
        )
        if not allowed:
            raise PermissionDenied(f"Role {role} not authorized to permanently delete {model_name}")

        # Captured before the `as conn` rebind below -- see _bulk_destroy's comment.
        injected_conn = conn
        table_name = model_config.get("table", model_name)
        # A destroyed tenant's memberships are deleted with it: in one transaction, or in one
        # batch() on a database without transactions.
        with_members = deletes_memberships(kirak, model_config)
        batched = with_members and lacks_transactions(dialect)
        ctx = txn_ctx if with_members and not batched else conn_ctx

        async with ctx(kirak, conn) as conn:
            async with conn.cursor() as cur:
                processed_params = ModelRouteParams.process_route_parameters(params, "destroy")
                refuse_unknown_filters(model_config, processed_params["query"])
                kirak.logger.debug(f"[HARD_DELETE] Processed Params {payload_shape(processed_params)}")

                query_filters = processed_params.get("query", {}) if processed_params else {}

                if not query_filters:
                    raise ValidationError("Hard delete operation requires query filters for safety")
                ModelManager.require_readable(model_config, role, [parse_field_operator(k)[0] for k in query_filters])

                # Build WHERE clause for records to delete
                where_clauses = []
                query_params = []

                # RLS WHERE fragment always goes first
                param_index = rls_end_index
                if rls_fragment is not None:
                    where_clauses.append(f"({rls_fragment})")
                    query_params.extend(rls_params)

                # Add user filter conditions using dialect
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

                where_clause = " AND ".join(where_clauses)

                # Build hard delete query
                qt = dialect.quote_identifier(table_name) if dialect else table_name
                sql_query = f"DELETE FROM {qt} WHERE {where_clause}"

                kirak.logger.debug("Hard Delete SQL: %s", sql_query)

                # Execute hard delete, after the memberships of the tenants it deletes
                statements = [(sql_query, tuple(query_params))]
                if with_members:
                    statements.insert(0, (memberships_delete(kirak, table_name, where_clause), tuple(query_params)))
                if batched:
                    affected_rows = (await conn.batch(statements))[-1].rowcount
                else:
                    for statement, statement_params in statements:
                        await cur.execute(statement, statement_params)
                    affected_rows = cur.rowcount

        if not affected_rows:
            return ModelSerializer.format_api_response(
                data={"deleted_count": 0},
                status=200,
                message="Not deleted"
            )
        # After the commit, so no read caches the rows from before it.
        await invalidate_after_write(kirak, injected_conn, model_name)
        return ModelSerializer.format_api_response(
            data={"deleted_count": affected_rows,},
            status=200,
            message=f"Permanently deleted {affected_rows} {model_name} record(s)"
        )

    except ValueError as e:
        # Validation errors are safe to show to users
        kirak.logger.warning(f"Validation error in _destroy: {e}")
        raise ValidationError(str(e))
    except PermissionError as e:
        # Permission errors are safe to show to users
        kirak.logger.warning(f"Permission error in _destroy: {e}")
        raise PermissionDenied(str(e))
    except (HTTPException, KirakException):
        # Preserve HTTPException with proper status codes (404, 403, etc.)
        raise
    except Exception as e:
        # Log full error details privately
        kirak.logger.error(f"Database error in _destroy for model {model_name}", exc_info=True, extra={"model": model_name})
        # Raise sanitized error (prevents exposing database schema/internals)
        raise DatabaseError("destroy", model_name)
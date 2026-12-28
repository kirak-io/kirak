# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from ..redact import payload_shape
from ..utils.model_manager import ModelManager
from ..utils.query_builder import parse_field_operator, build_condition, coerce_filter_value, refuse_unknown_filters
from ..utils.serializer import ModelSerializer
from ..utils.route_parameters import ModelRouteParams
from ..utils.query_cache import resolve_cache_config, get_cached, set_cached
from ..utils.db_conn import conn_ctx
from fastapi import HTTPException
from typing import Any, Dict, Optional
from ..exceptions import KirakException, ValidationError, PermissionDenied, DatabaseError, NotFoundError
from ..access import AccessPolicyEngine

async def _count(kirak, model_name: str, params: dict | None = None, current_user: Any = None, conn: Any = None) -> Dict[str, Any]:
    """Count records for the given model with filters and role-based access"""
    kirak.logger.debug(f"[COUNT] Model: {model_name}, Params {payload_shape(params)}")

    try:
        role = current_user['role']

        # Get model configuration
        model_config = ModelManager.get_model_config(kirak.models, model_name)
        if not model_config:
            raise NotFoundError(f"Model {model_name} not found")

        # Get readable fields for validation
        allowed_read_fields = ModelManager.get_allowed_fields_for_role(model_config, role, "read")

        # Get dialect for database-agnostic query building
        dialect = kirak.db.dialect if hasattr(kirak.db, 'dialect') else None

        # Access check + RLS resolution (three-path: access / auth / dev)
        allowed, rls_fragment, rls_params, rls_end_index = AccessPolicyEngine.check_and_get_rls(
            model_config, "count", current_user, dialect, 0
        )
        if not allowed:
            raise PermissionDenied(f"Role {role} not authorized to count {model_name}")

        processed_params = ModelRouteParams.process_route_parameters(params, "count")
        query_filters = processed_params.get("query", {}) if processed_params else {}
        group_by_field = processed_params.get("group_by") if processed_params else None

        kirak.logger.debug(f"Count filters: {query_filters}, group_by: {group_by_field}")
        refuse_unknown_filters(model_config, query_filters)
        ModelManager.require_readable(
            model_config, role,
            [parse_field_operator(k)[0] for k in query_filters] + ([group_by_field] if group_by_field else []),
        )
        table_name = model_config.get("table", model_name)
        qi = dialect.quote_identifier if dialect else lambda n: '"' + n.replace('"', '""') + '"'
        qt = qi(table_name)

        if group_by_field and group_by_field in allowed_read_fields:
            # Build GROUP BY count query
            sql_query = f"SELECT {qi(group_by_field)}, COUNT(*) as count FROM {qt}"
        else:
            # Build regular count query (existing behavior)
            sql_query = f"SELECT COUNT(*) as count FROM {qt}"

        query_params = []
        where_clauses = []

        # RLS WHERE fragment always goes first
        param_index = rls_end_index
        if rls_fragment is not None:
            where_clauses.append(f"({rls_fragment})")
            query_params.extend(rls_params)

        # Add user filter conditions using dialect
        if query_filters:
            for key, value in query_filters.items():
                field_name, operator = parse_field_operator(key)
                if field_name not in allowed_read_fields:
                    raise ValidationError(f"Field not readable for filter: {field_name}")
                condition, param_values, param_index = build_condition(
                    field_name, operator, coerce_filter_value(model_config, field_name, operator, value), dialect, param_index
                )
                where_clauses.append(condition)
                query_params.extend(param_values)

        # Add WHERE clauses
        if where_clauses:
            sql_query += " WHERE " + " AND ".join(where_clauses)

        # Add soft delete filter
        if model_config.get("soft_delete", False):
            if where_clauses:
                sql_query += " AND deleted_at IS NULL"
            else:
                sql_query += " WHERE deleted_at IS NULL"

        if group_by_field and group_by_field in allowed_read_fields:
            sql_query += f" GROUP BY {qi(group_by_field)} LIMIT 1000"

        kirak.logger.debug("Count SQL: %s", sql_query)

        # Check the cache once the query is fully resolved and before any DB call.
        # With an injected conn (a transaction): its uncommitted rows must not be cached, and a
        # cached result would miss them.
        cache_config = resolve_cache_config(kirak, model_name) if conn is None else None
        if cache_config:
            cached_response = await get_cached(model_name, sql_query, tuple(query_params))
            if cached_response is not None:
                return cached_response

        async with conn_ctx(kirak, conn) as conn:
            async with conn.cursor() as cur:
                # Execute count query
                await cur.execute(sql_query, tuple(query_params))

                if group_by_field and group_by_field in allowed_read_fields:
                    # Handle grouped results
                    results = await cur.fetchall()
                    if results:
                        # Convert to dictionary format {status: count, ...}
                        count_data = {}
                        for row in results:
                            status_value = row[group_by_field]
                            count_value = int(row["count"])
                            count_data[status_value] = count_value

                        response = ModelSerializer.format_api_response(
                            data=count_data,
                            status=200,
                            message="Records exists",
                        )
                    else:
                        response = ModelSerializer.format_api_response(
                            data={},
                            status=200,
                            message="No Records Found",
                        )
                else:
                    result = await cur.fetchone()
                    if result["count"]:
                        count_value = int(result["count"]) if result and "count" in result else 0
                        response = ModelSerializer.format_api_response(
                            data={"count": count_value},
                            status=200,
                            message="Records exists",
                        )

                    else:
                        response = ModelSerializer.format_api_response(
                            data={"count": 0},
                            status=200,
                            message="No Records Found"
                        )

                if cache_config:
                    await set_cached(model_name, sql_query, tuple(query_params), response, cache_config["ttl_seconds"])

                return response

    except ValueError as e:
        # Validation errors are safe to show to users
        kirak.logger.warning(f"Validation error in _count: {e}")
        raise ValidationError(str(e))
    except PermissionError as e:
        # Permission errors are safe to show to users
        kirak.logger.warning(f"Permission error in _count: {e}")
        raise PermissionDenied(str(e))
    except (HTTPException, KirakException):
        # Preserve HTTPException / KirakException with proper status codes (404, 403, etc.)
        raise
    except Exception as e:
        # Log full error details privately
        kirak.logger.error(f"Database error in _count for model {model_name}", exc_info=True, extra={"model": model_name})
        # Raise sanitized error (prevents exposing database schema/internals)
        raise DatabaseError("count", model_name)

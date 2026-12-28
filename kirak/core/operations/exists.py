# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from fastapi import HTTPException
from typing import Any, Dict, Optional
from ..redact import payload_shape
from ..utils.model_manager import ModelManager
from ..utils.query_builder import parse_field_operator, build_condition, coerce_filter_value, refuse_unknown_filters
from ..utils.serializer import ModelSerializer
from ..utils.route_parameters import ModelRouteParams
from ..utils.query_cache import resolve_cache_config, get_cached, set_cached
from ..utils.db_conn import conn_ctx
from ..exceptions import KirakException, ValidationError, PermissionDenied, NotFoundError, DatabaseError
from ..access import AccessPolicyEngine

async def _exists(kirak, model_name: str, params: dict | None = None, current_user: Any = None, conn: Any = None) -> Dict[str, Any]:
    """Check if any record exists matching the filters"""
    kirak.logger.debug(f"[EXISTS] Model: {model_name}, Params {payload_shape(params)}")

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

        # Access check + RLS resolution
        allowed, rls_fragment, rls_params, rls_end_index = AccessPolicyEngine.check_and_get_rls(
            model_config, "exists", current_user, dialect, 0
        )
        if not allowed:
            raise PermissionDenied(f"Role {role} not authorized to check existence of {model_name}")

        processed_params = ModelRouteParams.process_route_parameters(params, "exists")
        query_filters = processed_params.get("query", {}) if params else {}

        if not query_filters:
            raise ValidationError("Exists check requires query filters")
        refuse_unknown_filters(model_config, query_filters)
        ModelManager.require_readable(model_config, role, [parse_field_operator(k)[0] for k in query_filters])

        table_name = model_config.get("table", model_name)

        # Build WHERE clause using dialect
        where_clauses = []
        query_params = []

        # RLS WHERE fragment always goes first
        param_index = rls_end_index
        if rls_fragment is not None:
            where_clauses.append(f"({rls_fragment})")
            query_params.extend(rls_params)

        for key, value in query_filters.items():
            field_name, operator = parse_field_operator(key)
            if field_name not in allowed_read_fields:
                raise ValidationError(f"Field not readable for filter: {field_name}")
            condition, param_values, param_index = build_condition(
                field_name, operator, coerce_filter_value(model_config, field_name, operator, value), dialect, param_index
            )
            where_clauses.append(condition)
            query_params.extend(param_values)

        if not where_clauses:
            raise ValidationError("No valid filter conditions provided")

        where_clause = " AND ".join(where_clauses)

        # Add soft delete filter
        if model_config.get("soft_delete", False):
            where_clause += " AND deleted_at IS NULL"

        # Build EXISTS query
        qt = dialect.quote_identifier(table_name) if dialect else table_name
        sql_query = f"SELECT EXISTS(SELECT 1 FROM {qt} WHERE {where_clause}) AS record_exists"

        kirak.logger.debug("Exists SQL: %s", sql_query)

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
                # Execute exists check
                await cur.execute(sql_query, tuple(query_params))
                result = await cur.fetchone()

                # Return boolean
                exists = bool(result["record_exists"]) if result and "record_exists" in result else False
                response = ModelSerializer.format_api_response(
                    data={"exists": exists},
                    status=200,
                    message="Records exists" if exists else "No Records found",
                )

                if cache_config:
                    await set_cached(model_name, sql_query, tuple(query_params), response, cache_config["ttl_seconds"])

                return response

    except ValueError as e:
        # Validation errors are safe to show to users
        kirak.logger.warning(f"Validation error in _exists: {e}")
        raise ValidationError(str(e))
    except PermissionError as e:
        # Permission errors are safe to show to users
        kirak.logger.warning(f"Permission error in _exists: {e}")
        raise PermissionDenied(str(e))
    except (HTTPException, KirakException):
        # Preserve HTTPException / KirakException with proper status codes (404, 403, etc.)
        raise
    except Exception as e:
        # Log full error details privately
        kirak.logger.error(f"Database error in _exists for model {model_name}", exc_info=True, extra={"model": model_name})
        # Raise sanitized error (prevents exposing database schema/internals)
        raise DatabaseError("exists", model_name)

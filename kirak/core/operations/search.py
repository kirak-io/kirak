# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import math
from fastapi import HTTPException
from typing import Any, Dict, Optional
from ..redact import payload_shape
from ..utils.model_manager import ModelManager
from ..utils.query_builder import (
    parse_field_operator, build_condition, coerce_filter_value, build_order_by_clause, order_by_field_names,
    require_sortable, build_or_clause, or_group_field_names, refuse_unknown_filters,
)
from ..utils.serializer import ModelSerializer
from ..utils.route_parameters import ModelRouteParams
from ..utils.query_cache import resolve_cache_config, get_cached, set_cached
from ..utils.db_conn import conn_ctx
from ..exceptions import KirakException, ValidationError, PermissionDenied, NotFoundError, DatabaseError
from ..access import AccessPolicyEngine

async def _search(kirak, model_name: str, params: dict | None = None, current_user: Any = None, conn: Any = None) -> Dict[str, Any]:
    """Dedicated search function for searchable fields"""
    kirak.logger.debug(f"[SEARCH] Initial params {payload_shape(params)}")

    try:
        role = current_user['role']

        # Get model configuration
        model_config = ModelManager.get_model_config(kirak.models, model_name)
        if not model_config:
            raise NotFoundError(f"Model {model_name} not found")

        processed_params = ModelRouteParams.process_route_parameters(params, "search")
        query_filters = processed_params.get("query", {}) if processed_params else {}
        or_groups = processed_params.get("or_groups") if processed_params else None
        search_term = processed_params.get("search_term", "")

        # Pagination and ordering
        max_limit = model_config.get("max_limit", 1000)
        limit = min(processed_params.get("limit", 10) if processed_params else 10, max_limit)
        offset = processed_params.get("offset") if processed_params else None
        page = processed_params.get("page") if processed_params else None
        order_by = processed_params.get("order_by") if processed_params else None
        order = processed_params.get("order", "ASC") if processed_params else "ASC"
        select_fields = processed_params.get("select_fields") if processed_params else None

        # Get allowed fields for reading
        allowed_read_fields = ModelManager.get_allowed_fields_for_role(model_config, role, "read")
        if not allowed_read_fields:
            raise PermissionDenied(f"No readable fields for role {role}")

        final_fields_to_select = allowed_read_fields

        if select_fields:
            if isinstance(select_fields, str):
                requested_fields = [field.strip() for field in select_fields.split(',') if field.strip()]
            elif isinstance(select_fields, list):
                requested_fields = [str(field).strip() for field in select_fields if str(field).strip()]
            else:
                raise ValidationError("select_fields must be a string or list")

            if not requested_fields:
                raise ValidationError("select_fields cannot be empty")

            # Check if all requested fields are allowed for the user's role
            unauthorized_fields = [field for field in requested_fields if field not in allowed_read_fields]

            if unauthorized_fields:
                raise PermissionDenied(
                    f"Access denied for fields: {', '.join(unauthorized_fields)}. "
                    f"Allowed fields for role '{role}': {', '.join(allowed_read_fields)}"
                )

            # Use only the requested fields that are allowed
            final_fields_to_select = requested_fields

        refuse_unknown_filters(model_config, query_filters)
        ModelManager.require_readable(
            model_config, role,
            [parse_field_operator(k)[0] for k in query_filters] + or_group_field_names(or_groups)
            + order_by_field_names(order_by),
        )
        require_sortable(model_config, order_by_field_names(order_by))

        # From the readable fields, not the selected ones: selecting only "id" still searches.
        searchable_fields = ModelManager.get_searchable_fields(model_config, allowed_read_fields)
        if not searchable_fields:
            raise PermissionDenied(f"No searchable fields available for role {role}")

        # Get dialect for database-agnostic query building
        dialect = kirak.db.dialect if hasattr(kirak.db, 'dialect') else None

        # Access check + RLS resolution (three-path: access / auth / dev). The search terms take
        # the first placeholders (one per searchable field), so the RLS fragment's follow them:
        # numbered placeholders ($1, ?1) would otherwise name the same value twice.
        allowed, rls_fragment, rls_params, rls_end_index = AccessPolicyEngine.check_and_get_rls(
            model_config, "search", current_user, dialect, len(searchable_fields)
        )
        if not allowed:
            raise PermissionDenied(f"Role {role} not authorized to search {model_name}")

        def get_placeholder(index: int) -> str:
            if dialect:
                return dialect.placeholder(index)
            return "%s"


        # Validate search term
        final_search_term = search_term
        final_search_term = final_search_term.strip()

        # Build query
        table_name = model_config.get("table", model_name)
        qi = dialect.quote_identifier if dialect else lambda n: '"' + n.replace('"', '""') + '"'
        select_clause = ', '.join(qi(f) for f in final_fields_to_select)
        qt = qi(table_name)

        sql_query = f"SELECT {select_clause} FROM {qt}"
        query_params = []
        where_clauses = []
        param_index = 0

        # Build search conditions (OR across searchable fields)
        search_conditions = []
        search_value = f"%{final_search_term}%"

        for field_name in searchable_fields:
            ph = get_placeholder(param_index)
            qf = qi(field_name)
            # ilike: LIKE is case-insensitive on MySQL but not on PostgreSQL
            if dialect:
                search_conditions.append(dialect.ilike_condition(qf, ph))
            else:
                search_conditions.append(f"{qf} LIKE {ph}")
            query_params.append(search_value)
            param_index += 1

        # Add main search clause
        if search_conditions:
            search_clause = f"({' OR '.join(search_conditions)})"
            where_clauses.append(search_clause)

        # RLS WHERE fragment -- injected after search clause, before additional filters
        if rls_fragment is not None:
            where_clauses.append(f"({rls_fragment})")
            query_params.extend(rls_params)
        param_index = max(param_index, rls_end_index)

        # Add additional filters
        if query_filters:
            for key, value in query_filters.items():
                field_name, operator = parse_field_operator(key)
                # Every readable field, not only the selected ones: a filter on a field left
                # out of select still narrows the rows.
                if field_name not in allowed_read_fields:
                    raise ValidationError(f"Field not readable for filter: {field_name}")
                condition, param_values, param_index = build_condition(
                    field_name, operator, coerce_filter_value(model_config, field_name, operator, value), dialect, param_index
                )
                where_clauses.append(condition)
                query_params.extend(param_values)

        # Refused, not skipped; checked against every readable field, not only the selected ones.
        if or_groups is not None:
            or_clause, or_params, param_index = build_or_clause(
                or_groups, model_config, dialect, param_index, allowed_read_fields
            )
            where_clauses.append(or_clause)
            query_params.extend(or_params)

        # Append soft-delete filter before building WHERE so it flows through the query builder
        if model_config.get("soft_delete", False):
            where_clauses.append("deleted_at IS NULL")

        if where_clauses:
            sql_query += " WHERE " + " AND ".join(where_clauses)

        # Add ORDER BY clause
        order_clause = build_order_by_clause(order_by, order, allowed_read_fields, model_config, dialect)
        if order_clause:
            sql_query += f" {order_clause}"

        # Add pagination
        pagination_data = None
        total_count = 0
        needs_count = offset is not None or page is not None

        # WHERE-clause params only, captured before LIMIT/OFFSET are
        # appended below -- the count query (if any) reuses these.
        where_params_only = list(query_params)

        if needs_count:
            if page is not None and page > 0:
                calculated_offset = (page - 1) * limit
            else:
                calculated_offset = offset if offset is not None else 0

            ph_limit = get_placeholder(param_index)
            ph_offset = get_placeholder(param_index + 1)
            sql_query += f" LIMIT {ph_limit} OFFSET {ph_offset}"
            query_params.extend([limit, calculated_offset])
            param_index += 2
        else:
            ph_limit = get_placeholder(param_index)
            sql_query += f" LIMIT {ph_limit}"
            query_params.append(limit)
            param_index += 1

        kirak.logger.debug("Final SEARCH SQL: %s", sql_query)

        # Check the cache once the query is fully resolved and before any DB call -- a hit
        # skips the count query too, since both are captured together
        # under one cache entry keyed on this final sql+params.
        # With an injected conn (a transaction): its uncommitted rows must not be cached, and a
        # cached result would miss them.
        cache_config = resolve_cache_config(kirak, model_name) if conn is None else None
        if cache_config:
            cached_response = await get_cached(model_name, sql_query, tuple(query_params))
            if cached_response is not None:
                return cached_response

        async with conn_ctx(kirak, conn) as conn:
            async with conn.cursor() as cur:
                if needs_count:
                    # Build count query from components (string manipulation is fragile)
                    count_query = f"SELECT COUNT(*) as total FROM {qt}"
                    if where_clauses:
                        count_query += " WHERE " + " AND ".join(where_clauses)

                    await cur.execute(count_query, tuple(where_params_only))
                    count_result = await cur.fetchone()
                    # int(): a driver may type the count by its alias (see operations/fetch.py)
                    total_count = int(count_result['total']) if count_result else 0

                    total_pages = math.ceil(total_count / limit) if limit > 0 else 1

                    pagination_data = {
                        "limit": limit,
                        "page": page,
                        "offset": calculated_offset,
                        "total": total_count,
                        "total_pages": total_pages,
                        "has_more": page < total_pages if page is not None else calculated_offset + limit < total_count
                    }

                # Execute search
                await cur.execute(sql_query, tuple(query_params))
                rows = await cur.fetchall()

                if rows:
                    rows = ModelSerializer.format_multiselect_output(model_config, rows)
                    response = ModelSerializer.format_api_response(
                        data=rows,
                        status=200,
                        message="Records fetched successfully",
                        pagination=pagination_data
                    )

                else:
                    response = ModelSerializer.format_api_response(
                        data=rows,
                        status=200,
                        message="No Records found"
                    )

                if cache_config:
                    await set_cached(model_name, sql_query, tuple(query_params), response, cache_config["ttl_seconds"])

                return response

    except ValueError as e:
        # Validation errors are safe to show to users
        kirak.logger.warning(f"Validation error in _search: {e}")
        raise ValidationError(str(e))
    except PermissionError as e:
        # Permission errors are safe to show to users
        kirak.logger.warning(f"Permission error in _search: {e}")
        raise PermissionDenied(str(e))
    except (HTTPException, KirakException):
        # Preserve HTTPException / KirakException with proper status codes (404, 403, etc.)
        raise
    except Exception as e:
        # Log full error details privately
        kirak.logger.error(f"Database error in _search for model {model_name}", exc_info=True, extra={"model": model_name})
        # Raise sanitized error (prevents exposing database schema/internals)
        raise DatabaseError("search", model_name)

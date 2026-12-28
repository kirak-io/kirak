# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from fastapi import HTTPException
import math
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

# Models whose fetch left rows out with no limit given: warned once each per process, so a REST
# list read without a limit does not log on every request.
_warned_cut_reads: set = set()


def _warn_cut_read(kirak: Any, model_name: str, limit_given: bool, response: Any) -> None:
    """A warning the first time a fetch with no limit left rows out: the caller may
    believe it read every matching row."""
    if limit_given or model_name in _warned_cut_reads:
        return
    pagination = response.get("pagination") if isinstance(response, dict) else None
    if not (isinstance(pagination, dict) and pagination.get("has_more")):
        return
    _warned_cut_reads.add(model_name)
    kirak.logger.warning(
        "[FETCH] %s: more rows matched than the default page of %s, and only the page was returned. "
        "Pass limit= for a larger read, or page through the rows while pagination.has_more is true.",
        model_name, pagination.get("limit"))


async def _fetch(kirak: Any, model_name: str, params: dict = None, current_user: Any = None, conn: Any = None) -> Dict[str, Any]:
    """Generic fetch function for any model"""
    kirak.logger.debug(f"[FETCH] Model: {model_name}, Params {payload_shape(params)}")

    try:
        role = current_user['role']

        model_config = ModelManager.get_model_config(kirak.models, model_name)
        if not model_config:
            raise NotFoundError(f"Model {model_name} not found")

        # Process parameters (just removes reserved fields)
        processed_params = ModelRouteParams.process_route_parameters(params, "fetch")
        limit_given = isinstance(params, dict) and params.get("limit") not in (None, "")

        query_filters = processed_params.get("query", {}) if processed_params else {}
        or_groups = processed_params.get("or_groups") if processed_params else None
        max_limit = model_config.get("max_limit", 1000)
        limit = min(processed_params.get("limit", 10) if processed_params else 10, max_limit)
        offset = processed_params.get("offset") if processed_params else None
        page = processed_params.get("page") if processed_params else None
        # ORDER BY parameters
        order_by = processed_params.get("order_by") if processed_params else None
        order = processed_params.get("order", "ASC") if processed_params else "ASC"
        select_fields = processed_params.get("select_fields") if processed_params else None

        allowed_fields = ModelManager.get_allowed_fields_for_role(model_config, role, "read")
        if not allowed_fields:
            raise PermissionDenied(f"No readable fields for role {role}")

        final_fields_to_select = allowed_fields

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
            unauthorized_fields = [field for field in requested_fields if field not in allowed_fields]

            if unauthorized_fields:
                raise PermissionDenied(
                    f"Access denied for fields: {', '.join(unauthorized_fields)}. "
                    f"Allowed fields for role '{role}': {', '.join(allowed_fields)}"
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

        # Get dialect for database-agnostic query building
        dialect = kirak.db.dialect if hasattr(kirak.db, 'dialect') else None

        # Access check + RLS resolution (three-path: access / auth / dev)
        allowed, rls_fragment, rls_params, rls_end_index = AccessPolicyEngine.check_and_get_rls(
            model_config, "fetch", current_user, dialect, 0
        )
        if not allowed:
            raise PermissionDenied(f"Role {role} not authorized to fetch {model_name}")


        table_name = model_config.get("table", model_name)
        qi = dialect.quote_identifier if dialect else lambda n: '"' + n.replace('"', '""') + '"'
        select_clause = ', '.join(qi(f) for f in final_fields_to_select)
        qt = qi(table_name)

        sql_query = f"SELECT {select_clause} FROM {qt}"
        query_params = []
        where_clauses = []

        param_index = rls_end_index

        # Soft-delete filter is framework-controlled and must be applied
        # first so user-supplied filters cannot override or interact with it.
        is_soft_delete = model_config.get("soft_delete", False)
        if is_soft_delete:
            where_clauses.append("deleted_at IS NULL")

        # RLS WHERE fragment (parameterized, safe)
        if rls_fragment is not None:
            where_clauses.append(f"({rls_fragment})")
            query_params.extend(rls_params)

        # Strip any user-supplied deleted_at filters -- callers must not
        # be able to query soft-deleted records through the fetch API.
        if is_soft_delete:
            query_filters = {
                k: v for k, v in query_filters.items()
                if not parse_field_operator(k)[0].startswith("deleted_at")
            }

        # Build user WHERE conditions using dialect. Filter keys are
        # validated against the role's readable fields first -- an
        # unvalidated key reaches SQL as a raw column expression, so a
        # crafted key (e.g. "1=1 OR user_id") would break out of the
        # ANDed RLS fragment and read other callers' rows. Every other
        # CRUD operation performs this same check.
        for key, value in query_filters.items():
            field_name, operator = parse_field_operator(key)
            if field_name not in allowed_fields:
                raise ValidationError(f"Field not readable for filter: {field_name}")

            condition, param_values, param_index = build_condition(
                field_name, operator, coerce_filter_value(model_config, field_name, operator, value), dialect, param_index
            )
            where_clauses.append(condition)
            query_params.extend(param_values)

        # Refused, not skipped: a dropped alternative would change which rows match.
        if or_groups is not None:
            or_clause, or_params, param_index = build_or_clause(
                or_groups, model_config, dialect, param_index, allowed_fields
            )
            where_clauses.append(or_clause)
            query_params.extend(or_params)

        if where_clauses:
            sql_query += " WHERE " + " AND ".join(where_clauses)

        # Add ORDER BY clause
        order_clause = build_order_by_clause(
            order_by, order, allowed_fields, model_config, dialect
        )
        if order_clause:
            sql_query += f" {order_clause}"

        # Add pagination
        pagination_data = None
        total_count = 0
        needs_count = offset is not None or page is not None

        # Helper function for placeholders
        def get_placeholder(index: int) -> str:
            if dialect:
                return dialect.placeholder(index)
            return "%s"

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
            # One row more than the page: when it comes back, rows were left out (has_more),
            # told without a COUNT query. It is dropped before the response.
            ph_limit = get_placeholder(param_index)
            sql_query += f" LIMIT {ph_limit}"
            query_params.append(limit + 1)
            param_index += 1

        # Check the cache once the query is fully resolved (RLS, filters, pagination all
        # applied) and before any DB call -- a hit skips the count query
        # too, since both are captured together under one cache entry
        # keyed on this final sql+params.
        # With an injected conn (a transaction): its uncommitted rows must not be cached, and a
        # cached result would miss them.
        cache_config = resolve_cache_config(kirak, model_name) if conn is None else None
        if cache_config:
            cached_response = await get_cached(model_name, sql_query, tuple(query_params))
            if cached_response is not None:
                _warn_cut_read(kirak, model_name, limit_given, cached_response)
                return cached_response

        async with conn_ctx(kirak, conn) as conn:
            async with conn.cursor() as cur:
                if needs_count:
                    # Rebuild count query from base components rather than mutating the
                    # SELECT string -- field names in the select list could also appear in
                    # WHERE conditions and break a naive str.replace approach.
                    count_query = f"SELECT COUNT(*) as total FROM {qt}"
                    if where_clauses:
                        count_query += " WHERE " + " AND ".join(where_clauses)

                    await cur.execute(count_query, tuple(where_params_only))
                    count_result = await cur.fetchone()
                    # int(): a driver may type the count by its alias (Studio's D1 driver decodes
                    # "total" as the models declare it, Decimal when a model has a decimal total);
                    # the route's JSONResponse cannot serialize Decimal.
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

                await cur.execute(sql_query, tuple(query_params))
                rows = await cur.fetchall()

                if not needs_count:
                    pagination_data = {"limit": limit, "has_more": len(rows) > limit}
                    rows = rows[:limit]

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
                        message="No Records found",
                        pagination=pagination_data
                    )

                if cache_config:
                    await set_cached(model_name, sql_query, tuple(query_params), response, cache_config["ttl_seconds"])

                _warn_cut_read(kirak, model_name, limit_given, response)
                return response

    except ValueError as e:
        # Validation errors are safe to show to users
        kirak.logger.warning(f"Validation error in _fetch: {e}")
        raise ValidationError(str(e))
    except PermissionError as e:
        # Permission errors are safe to show to users
        kirak.logger.warning(f"Permission error in _fetch: {e}")
        raise PermissionDenied(str(e))
    except (HTTPException, KirakException):
        # Preserve HTTPException / KirakException with proper status codes (404, 403, etc.)
        raise
    except Exception as e:
        # Log full error details privately
        kirak.logger.error(f"Database error in _fetch for model {model_name}", exc_info=True, extra={"model": model_name})
        # Raise sanitized error (prevents exposing database schema/internals)
        raise DatabaseError("fetch", model_name)

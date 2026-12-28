# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
The params dict every CRUD operation takes, one shape for all of them:

    {"where": {<filters>}, "data": <payload>, <options>}

Filters only ever go under "where" and the payload only under "data"; every other key is an
option the operation names in OPERATION_KEYS. Any other key is refused, so a misplaced filter
fails loudly instead of being dropped (a dropped filter widens a read or a write).

The facade builds this dict from its arguments (kirak.fetch(model, where, limit=...)), REST
builds it from the query string or body (crud_router.py), GraphQL from its arguments, and the
before_* hooks receive it.
"""
from typing import Any, Dict, Mapping, Optional

from ..exceptions import ValidationError
from .query_builder import refuse_null_value

# "or" is a GraphQL argument and REST never takes it. "or_groups" is the key GraphQL hands
# the filter layer; only fetch and search apply it.
OR_KEYS = ("or", "or_groups")
OR_REFUSAL = "'or' is only available on GraphQL fetch and search"

_PAGING = ("limit", "offset", "page", "order_by", "order", "select")

# The keys each operation takes. "where" holds the filters and "data" the payload.
OPERATION_KEYS: Dict[str, tuple] = {
    "fetch": ("where", "or_groups", *_PAGING),
    "search": ("search", "where", "or_groups", *_PAGING),
    "count": ("where", "group_by"),
    "exists": ("where",),
    "create": ("data", "batch_size", "chunk_size"),
    "update": ("where", "data", "batch_size", "chunk_size"),
    "upsert": ("where", "data"),
    "delete": ("where", "chunk_size"),
    "destroy": ("where", "chunk_size"),
    "restore": ("where", "data"),
}

# The options a REST query string may carry for an operation: every other query key is a filter.
QUERY_OPTIONS: Dict[str, frozenset] = {
    op: frozenset(k for k in keys if k not in ("where", "data", "or_groups"))
    for op, keys in OPERATION_KEYS.items()
}


def refuse_or_keys(filters: Any) -> None:
    """Refuse a REST filter that uses an OR key. Dropping it would widen the write or read."""
    if isinstance(filters, dict) and any(key in filters for key in OR_KEYS):
        raise ValidationError(OR_REFUSAL)


def crud_params(operation: str, params: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """params checked against the operation's keys, with "where" always a dict.

    Keys starting with "_" are a hook's own and pass through untouched."""
    if params is None:
        params = {}
    if not isinstance(params, Mapping):
        raise ValidationError(f"{operation} params must be an object")
    allowed = OPERATION_KEYS[operation]
    unknown = sorted(str(k) for k in params if k not in allowed and not str(k).startswith("_"))
    if unknown:
        hint = " Filters go under 'where'." if "where" in allowed else ""
        if "data" in allowed:
            hint += " Field values go under 'data'."
        raise ValidationError(
            f"Unknown parameter(s) for {operation}: {', '.join(unknown)}.{hint}",
            field=unknown[0],
        )
    parsed = dict(params)
    if "where" in allowed:
        where = parsed.get("where")
        if where is None:
            where = {}
        if not isinstance(where, Mapping):
            raise ValidationError("'where' must be an object of filters")
        refuse_or_keys(where)
        parsed["where"] = dict(where)
    return parsed


def build_params(**parts: Any) -> Dict[str, Any]:
    """The params dict from the facade's arguments, leaving out the ones not given."""
    return {key: value for key, value in parts.items() if value is not None}


def bulk_ids(params: Optional[Mapping[str, Any]]) -> Optional[list]:
    """The ids of a delete or destroy whose only filter is {"id__in": [...]}: those run in
    chunks (delete.py, destroy.py). None for any other filter."""
    where = params.get("where") if isinstance(params, Mapping) else None
    if not isinstance(where, Mapping) or list(where) != ["id__in"]:
        return None
    ids = where["id__in"]
    refuse_null_value("id", "IN", ids)
    return list(ids) if isinstance(ids, (list, tuple)) else None


def split_query(operation: str, query: Mapping[str, Any]) -> Dict[str, Any]:
    """A REST query string as params: the operation's options stay top-level, every other key
    is a filter under "where"."""
    options = QUERY_OPTIONS[operation]
    refuse_or_keys(query)
    params: Dict[str, Any] = {k: v for k, v in query.items() if k in options}
    where = {k: v for k, v in query.items() if k not in options}
    if where:
        params["where"] = where
    return params


class ModelRouteParams:

    @staticmethod
    def process_route_parameters(params: Optional[Mapping[str, Any]], operation: str) -> dict:
        """A read's params checked (crud_params) and its options converted: limit, offset and
        page to integers, order_by to a list of fields."""
        parsed = crud_params(operation, params)
        limit = parsed.get("limit", 10)
        offset = parsed.get("offset")
        page = parsed.get("page")
        order_by = parsed.get("order_by")
        if isinstance(order_by, str):
            order_by = [f.strip() for f in order_by.split(",") if f.strip()]
        try:
            limit = int(limit)
            offset = int(offset) if offset not in (None, "") else None
            page = int(page) if page not in (None, "") else None
        except (TypeError, ValueError):
            raise ValidationError("limit, offset and page must be integers")
        for name, value, floor in (("limit", limit, 1), ("offset", offset, 0), ("page", page, 0)):
            if value is not None and value < floor:
                raise ValidationError(f"{name} must be at least {floor}", field=name)
        search = parsed.get("search")
        if search is not None and not isinstance(search, str):
            raise ValidationError("'search' must be text", field="search")
        return {
            "query": parsed.get("where", {}),
            "limit": limit,
            "offset": offset,
            "page": page,
            "order_by": order_by or None,
            "order": parsed.get("order") or "ASC",
            "search_term": parsed.get("search") or "",
            "select_fields": parsed.get("select") or "",
            "group_by": parsed.get("group_by"),
            "or_groups": parsed.get("or_groups"),
        }

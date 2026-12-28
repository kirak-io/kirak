# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A filter may only name a field of the model. An unknown key used to be dropped with a
warning, so `where: {stauts: "open"}` updated or deleted more rows than asked for, and
`GET /tasks/fetch?statuss=open` returned rows the caller meant to filter out."""
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from kirak.core.database.dialects.postgres import PostgresDialect
from kirak.core.exceptions import ValidationError
from kirak.core.operations.count import _count
from kirak.core.operations.exists import _exists
from kirak.core.operations.fetch import _fetch
from kirak.core.operations.search import _search
from kirak.core.utils.query_builder import refuse_unknown_filters

_PLAIN = {"schema": {"status": {"type": "string"}}}
_ALL = [{"role": "*"}]
_TASKS = {
    "table": "tasks",
    "schema": {"name": {"type": "string", "searchable": True}, "status": {"type": "string"}},
    "access": {"fetch": _ALL, "search": _ALL, "count": _ALL, "exists": _ALL},
}
_READS = {"fetch": _fetch, "search": _search, "count": _count, "exists": _exists}
_SOFT = {"schema": {"status": {"type": "string"}}, "soft_delete": True}


@pytest.mark.parametrize("filters", [
    {"stauts": "open"},
    {"status": "open", "stauts__ne": "x"},
    {"limit": "1"},
    {"deleted_at": None},
])
def test_unknown_key_is_refused(filters):
    with pytest.raises(ValidationError, match="Unknown filter field"):
        refuse_unknown_filters(_PLAIN, filters)


@pytest.mark.parametrize("filters", [
    {"status": "open"},
    {"status__in": "a,b"},
    {"id": 3},
    {"created_at__gte": "2026-01-01"},
    {"updated_at__is_null": True},
])
def test_known_fields_and_implicit_columns_pass(filters):
    refuse_unknown_filters(_PLAIN, filters)


def test_deleted_at_is_known_only_on_soft_delete_models():
    refuse_unknown_filters(_SOFT, {"deleted_at__is_not_null": True})
    with pytest.raises(ValidationError):
        refuse_unknown_filters(_PLAIN, {"deleted_at__is_not_null": True})


def test_only_dictionaries_are_checked():
    refuse_unknown_filters(_PLAIN, None)
    refuse_unknown_filters(_PLAIN, [("stauts", "open")])


def _kirak():
    return SimpleNamespace(models={"tasks": _TASKS}, db=SimpleNamespace(dialect=PostgresDialect()),
                           logger=logging.getLogger("test"))


@pytest.mark.parametrize("operation", sorted(_READS))
async def test_a_read_refuses_an_unknown_filter_key(operation):
    with pytest.raises(ValidationError, match=r"Unknown filter field\(s\): statuss"):
        params = {"where": {"statuss": "open"}}
        if operation in ("fetch", "search"):
            params["limit"] = "5"
        if operation == "search":
            params["search"] = "x"
        await _READS[operation](_kirak(), "tasks", params, {"role": "admin"})


@pytest.mark.parametrize("operation", ["fetch", "search"])
async def test_reserved_parameters_and_operator_suffixes_are_not_filters(operation):
    """Reaches the cache lookup, so no key was refused before the query was built."""
    get_cached = AsyncMock(return_value={"statusCode": 200, "data": []})
    params = {"where": {"status__in": "open,done"}, "limit": "5", "order_by": "name", "select": "name"}
    if operation == "search":
        params["search"] = "x"
    with patch(f"kirak.core.operations.{operation}.resolve_cache_config",
               return_value={"enabled": True, "ttl_seconds": 60}), \
            patch(f"kirak.core.operations.{operation}.get_cached", get_cached):
        await _READS[operation](_kirak(), "tasks", params, {"role": "admin"})
    assert get_cached.await_count == 1


async def test_search_filters_on_a_readable_field_left_out_of_select():
    """The filter used to be checked against the selected fields only, so status was dropped."""
    get_cached = AsyncMock(return_value={"statusCode": 200, "data": []})
    with patch("kirak.core.operations.search.resolve_cache_config",
               return_value={"enabled": True, "ttl_seconds": 60}), \
            patch("kirak.core.operations.search.get_cached", get_cached):
        await _search(_kirak(), "tasks", {"where": {"status": "open"}, "search": "ink", "select": "name"}, {"role": "admin"})
    _, sql, params = get_cached.await_args.args
    assert '"status" = ' in sql
    assert "open" in params

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The "or" filter group: each filter object is an AND of its keys, the objects are ORed.
Unit tests on the generated SQL fragment for each dialect."""
import pytest

from kirak.core.database.dialects.mysql import MySQLDialect
from kirak.core.database.dialects.postgres import PostgresDialect
from kirak.core.database.dialects.sqlite import SQLiteDialect
from kirak.core.exceptions import ValidationError
from kirak.core.utils.query_builder import OR_MAX_GROUPS, build_or_clause

_MODEL = {
    "schema": {
        "status": {"type": "string"},
        "priority": {"type": "integer"},
        "assignee_id": {"type": "integer"},
    }
}
_ALLOWED = ["status", "priority", "assignee_id"]


def _build(groups, dialect=None, start=0, allowed=_ALLOWED):
    return build_or_clause(groups, _MODEL, dialect, start, allowed)


def test_two_objects_are_ored_in_a_parenthesised_group():
    clause, params, _ = _build([{"status": "open"}, {"priority__gte": 3}], PostgresDialect())
    assert clause.startswith("(") and clause.endswith(")")
    assert " OR " in clause
    assert params == ["open", 3]


def test_keys_in_one_object_are_anded():
    clause, params, _ = _build([{"status": "open", "priority__gte": 3}], PostgresDialect())
    assert " AND " in clause
    assert " OR " not in clause
    assert params == ["open", 3]


def test_parameter_index_continues_from_the_given_start():
    clause, params, next_index = _build(
        [{"status": "open"}, {"priority__gte": 3}], PostgresDialect(), start=5)
    assert "$6" in clause and "$7" in clause
    assert next_index == 7
    assert params == ["open", 3]


@pytest.mark.parametrize("dialect", [MySQLDialect(), SQLiteDialect()])
def test_non_postgres_dialects_use_their_placeholders(dialect):
    clause, params, _ = _build([{"status": "open"}, {"priority__gte": 3}], dialect)
    assert "$" not in clause
    assert len(params) == 2


def test_is_null_takes_no_parameter():
    clause, params, _ = _build([{"assignee_id__is_null": True}], PostgresDialect())
    assert "IS NULL" in clause
    assert params == []


def test_values_are_coerced_to_the_field_type():
    _, params, _ = _build([{"priority__gte": "3"}], PostgresDialect())
    assert params == [3]


def test_in_operator_expands_its_list():
    clause, params, next_index = _build([{"priority__in": [1, 2, 3]}], PostgresDialect())
    assert "IN (" in clause
    assert params == [1, 2, 3]
    assert next_index == 3


@pytest.mark.parametrize("groups", [
    [],
    "status = open",
    None,
])
def test_list_must_be_a_non_empty_list(groups):
    with pytest.raises(ValidationError, match="'or' takes"):
        _build(groups)


@pytest.mark.parametrize("group", [{}, "open", ["open"], None])
def test_each_item_must_be_a_non_empty_filter_object(group):
    with pytest.raises(ValidationError, match="filter object"):
        _build([{"status": "open"}, group])


def test_over_the_cap_is_refused():
    groups = [{"status": "open"}] * (OR_MAX_GROUPS + 1)
    with pytest.raises(ValidationError, match="at most"):
        _build(groups)


def test_at_the_cap_is_accepted():
    clause, _, _ = _build([{"status": "open"}] * OR_MAX_GROUPS, PostgresDialect())
    assert clause.count(" OR ") == OR_MAX_GROUPS - 1


def test_unknown_field_is_refused_not_skipped():
    with pytest.raises(ValidationError, match="nope"):
        _build([{"status": "open"}, {"nope": 1}])


def test_unreadable_field_is_refused_not_skipped():
    with pytest.raises(ValidationError, match="priority"):
        _build([{"status": "open"}, {"priority": 1}], allowed=["status"])


@pytest.mark.parametrize("key", ["or", "or_groups"])
def test_nested_or_is_refused(key):
    with pytest.raises(ValidationError, match="nested"):
        _build([{"status": "open", key: [{"status": "x"}]}])


def test_only_fetch_and_search_may_pass_or_groups():
    from kirak.core.utils.route_parameters import ModelRouteParams

    groups = [{"status": "open"}]
    with pytest.raises(ValidationError, match="Unknown parameter"):
        ModelRouteParams.process_route_parameters({"or_groups": groups, "where": {"status": "open"}}, "count")
    processed = ModelRouteParams.process_route_parameters({"or_groups": groups}, "fetch")
    assert processed["or_groups"] == groups
    assert "or_groups" not in processed["query"]


def test_a_raw_or_key_is_refused_even_for_fetch_and_search():
    from kirak.core.utils.route_parameters import ModelRouteParams

    with pytest.raises(ValidationError, match="only available on GraphQL fetch and search"):
        ModelRouteParams.process_route_parameters({"where": {"or": "open"}}, "fetch")


def test_rest_request_with_or_in_the_query_string_is_refused():
    import asyncio

    from starlette.requests import Request

    from kirak.core.engine import CrudEngine

    engine = CrudEngine(models={}, db_pool=None, auth=None)
    for query in (b"or=open", b"or_groups=open", b"status=open&or=1"):
        scope = {"type": "http", "method": "GET", "path": "/t", "headers": [], "query_string": query}
        with pytest.raises(ValidationError, match="only available on GraphQL fetch and search"):
            asyncio.run(engine.process_request(Request(scope)))


async def test_an_or_query_and_an_and_query_with_the_same_keys_are_cached_apart():
    """The query cache keys an entry by its SQL and parameters, so an OR of two filters must never be
    answered from the cache entry of the AND of the same filters."""
    import logging
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    from kirak.core.operations.fetch import _fetch
    from kirak.core.utils.query_cache import _entry_key

    model = {**_MODEL, "table": "tasks", "access": {"fetch": [{"role": "*"}]}}
    kirak = SimpleNamespace(models={"tasks": model}, db=SimpleNamespace(dialect=PostgresDialect()),
                            logger=logging.getLogger("test"))
    get_cached = AsyncMock(return_value={"statusCode": 200, "data": []})
    with patch("kirak.core.operations.fetch.resolve_cache_config", return_value={"enabled": True, "ttl_seconds": 60}), \
            patch("kirak.core.operations.fetch.get_cached", get_cached):
        await _fetch(kirak, "tasks", {"where": {"status": "open", "priority": 3}}, {"role": "admin"})
        await _fetch(kirak, "tasks", {"or_groups": [{"status": "open"}, {"priority": 3}]}, {"role": "admin"})
    (_, and_sql, and_params), (_, or_sql, or_params) = (c.args for c in get_cached.await_args_list)
    assert " OR " not in and_sql and " OR " in or_sql
    assert _entry_key("tasks", 0, and_sql, and_params) != _entry_key("tasks", 0, or_sql, or_params)

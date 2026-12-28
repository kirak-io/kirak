# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""An "or" group on fetch and search, on every database: the rows match a hand-checked answer,
and an alternative cannot reach rows the caller's row rule or soft delete excludes.

SQLite runs without a server; MySQL and PostgreSQL need KIRAK_INTEGRATION=1 and
tests/docker-compose.yml."""
from __future__ import annotations

import os

import pytest
import pytest_asyncio

from kirak.cli.ddl import generate_create_table
from kirak.core.context import set_user_context
from kirak.core.database.factory import create_database_driver
from kirak.core.engine import CrudEngine
from kirak.core.exceptions import PermissionDenied, ValidationError
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

_ADMIN = {"id": 99, "user_id": 99, "role": "admin", "token": None}
_OWNER = {"id": 7, "user_id": 7, "role": "user", "token": None}
_MODELS = {
    "or_people": {
        "table": "or_people",
        "schema": {"name": {"type": "string"}},
        "access": {"fetch": [{"role": "*"}], "create": [{"role": "admin"}]},
    },
    "or_tasks": {
        "table": "or_tasks",
        "soft_delete": True,
        "schema": {
            "name": {"type": "string", "searchable": True},
            "status": {"type": "string"},
            "priority": {"type": "integer"},
            "owner_id": {"type": "integer", "foreign_key": True,
                         "relationship": {"model": "or_people", "foreign_key": "id"}},
            "secret": {"type": "string"},
        },
        "access": {
            "fields": {"secret": {"read": ["admin"]}},
            "fetch": [{"role": "user", "condition": "owner_id = {user_id}"}, {"role": "admin"}],
            "search": [{"role": "user", "condition": "owner_id = {user_id}"}, {"role": "admin"}],
            "create": [{"role": "admin"}],
            "update": [{"role": "admin"}],
            "restore": [{"role": "admin"}],
            "delete": [{"role": "admin"}],
        },
    },
}
_ROWS = {
    "alpha ink": {"owner_id": 7, "status": "open", "priority": 1},
    "beta": {"owner_id": 7, "status": "done", "priority": 5},        # soft-deleted below
    "gamma": {"owner_id": 7, "status": "blocked", "priority": 4},
    "delta ink": {"owner_id": 7, "status": "done", "priority": 6},
    "ink": {"owner_id": 8, "status": "open", "priority": 5},          # another owner
}


@pytest_asyncio.fixture(params=ENGINES)
async def engine(request, tmp_path_factory):
    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory))
    await db.connect()

    async def execute(*statements):
        async with db.acquire() as conn:
            async with conn.cursor() as cur:
                for statement in statements:
                    await cur.execute(statement)

    drops = ["DROP TABLE IF EXISTS or_tasks", "DROP TABLE IF EXISTS or_people"]
    await execute(*drops, *(generate_create_table(name, _MODELS[name], request.param)
                            for name in ("or_people", "or_tasks")))
    crud = CrudEngine(models=_MODELS, db_pool=db, auth=None)
    set_user_context(_ADMIN)
    await crud.create("or_people", {"name": "Owner"})
    ids = {}
    for name, data in _ROWS.items():
        result = await crud.create("or_tasks", {"name": name, **data})
        ids[name] = result["data"]["id"]
    await crud.delete("or_tasks", {"id__in": [ids["beta"]]})
    try:
        yield crud
    finally:
        await execute(*drops)
        await db.disconnect()


async def _names(rows):
    return sorted(row["name"] for row in rows["data"])


async def _fetch(engine, params, user=_OWNER):
    set_user_context(user)
    where = {k: v for k, v in params.items() if k != "or_groups"}
    return await _names(await engine.fetch("or_tasks", where, or_groups=params.get("or_groups")))


async def test_two_alternatives_are_ored(engine):
    params = {"or_groups": [{"status": "open"}, {"priority__gte": 6}]}
    assert await _fetch(engine, params) == ["alpha ink", "delta ink"]


async def test_keys_in_one_alternative_are_anded(engine):
    assert await _fetch(engine, {"or_groups": [{"status": "blocked", "priority__gte": 5}]}) == []
    assert await _fetch(engine, {"or_groups": [{"status": "blocked", "priority__gte": 4}]}) == ["gamma"]


async def test_alternatives_are_anded_with_plain_filters(engine):
    params = {"name__like": "ink", "or_groups": [{"status": "open"}, {"priority__gte": 6}]}
    assert await _fetch(engine, params) == ["alpha ink", "delta ink"]


async def test_an_alternative_cannot_reach_another_owners_rows(engine):
    # "ink" (owner 8) is open, so only the row rule keeps it out.
    assert await _fetch(engine, {"or_groups": [{"status": "open"}]}) == ["alpha ink"]


async def test_an_alternative_cannot_reach_soft_deleted_rows(engine):
    params = {"or_groups": [{"deleted_at__is_not_null": True}, {"status": "open"}]}
    assert await _fetch(engine, params) == ["alpha ink"]


async def test_admin_sees_rows_of_every_owner(engine):
    params = {"or_groups": [{"status": "open"}]}
    assert await _fetch(engine, params, user=_ADMIN) == ["alpha ink", "ink"]


async def test_search_applies_the_term_and_the_groups(engine):
    set_user_context(_OWNER)
    result = await engine.search("or_tasks", "ink", or_groups=[{"status": "open"}, {"priority__gte": 6}])
    assert await _names(result) == ["alpha ink", "delta ink"]


async def test_search_count_matches_the_page_total(engine):
    set_user_context(_OWNER)
    result = await engine.search("or_tasks", "ink", limit=1, page=1,
                                 or_groups=[{"status": "open"}, {"priority__gte": 6}])
    assert result["pagination"]["total"] == 2


# GraphQL: "or" is an argument of a query, next to the filters. Each item is a filter object.

async def _graph_names(engine, query, user=_OWNER):
    set_user_context(user)
    result = await engine.graphql({"query": query})
    assert "errors" not in result, result
    return sorted(row["name"] for row in result["data"]["or_tasks"])


async def test_graphql_or_argument_ors_its_items(engine):
    query = '{ or_tasks(or: [{status: {eq: "open"}}, {priority: {gte: 6}}]) { name } }'
    assert await _graph_names(engine, query) == ["alpha ink", "delta ink"]


async def test_graphql_keys_in_one_item_are_anded(engine):
    query = '{ or_tasks(or: [{status: {eq: "blocked"}, priority: {gte: 5}}]) { name } }'
    assert await _graph_names(engine, query) == []


async def test_graphql_or_is_anded_with_the_other_arguments(engine):
    query = '{ or_tasks(name: {like: "ink"}, or: [{status: {eq: "open"}}, {priority: {gte: 6}}]) { name } }'
    assert await _graph_names(engine, query) == ["alpha ink", "delta ink"]


async def test_graphql_or_with_search(engine):
    query = '{ or_tasks(search: "ink", or: [{status: {eq: "open"}}, {priority: {gte: 6}}]) { name } }'
    assert await _graph_names(engine, query) == ["alpha ink", "delta ink"]


async def test_graphql_or_takes_is_null(engine):
    query = '{ or_tasks(or: [{owner_id: {is_null: true}}, {status: {eq: "blocked"}}]) { name } }'
    assert await _graph_names(engine, query) == ["gamma"]


async def test_graphql_or_variable(engine):
    set_user_context(_OWNER)
    result = await engine.graphql({
        "query": "query Q($groups: [JSON]) { or_tasks(or: $groups) { name } }",
        "variables": {"groups": [{"status": {"eq": "open"}}, {"priority": {"gte": 6}}]},
    })
    assert "errors" not in result, result
    assert sorted(row["name"] for row in result["data"]["or_tasks"]) == ["alpha ink", "delta ink"]


@pytest.mark.parametrize("argument", [
    '"open"',
    "[]",
    "[{}]",
    '[{or: [{status: {eq: "open"}}]}]',
    '[{nope: {eq: 1}}]',
    '[{status: {bogus: "x"}}]',
    '[{priority: {gte: "three"}}]',
])
async def test_graphql_or_refuses_malformed_input(engine, argument):
    set_user_context(_OWNER)
    with pytest.raises(ValidationError):
        await engine.graphql({"query": f"{{ or_tasks(or: {argument}) {{ name }} }}"})


async def test_graphql_or_with_a_relationship_selection_is_refused(engine):
    set_user_context(_OWNER)
    with pytest.raises(ValidationError, match="relationship"):
        await engine.graphql({"query": '{ or_tasks(or: [{status: {eq: "open"}}]) { name owner_id { name } } }'})


async def test_graphql_or_on_an_aggregate_is_refused(engine):
    set_user_context(_OWNER)
    with pytest.raises(ValidationError):
        await engine.graphql({"query": '{ or_tasks_aggregate(or: [{status: {eq: "open"}}]) { count } }'})


async def test_graphql_or_on_a_mutation_is_refused_and_writes_nothing(engine):
    set_user_context(_ADMIN)
    with pytest.raises(ValidationError):
        await engine.graphql({"query": 'mutation { deleteOrTasks(where: {or: [{status: {eq: "open"}}]}) }'})
    set_user_context(_OWNER)
    assert await _graph_names(engine, '{ or_tasks(status: {eq: "open"}) { name } }') == ["alpha ink"]


# REST never takes "or": a write whose where carries it is refused, not narrowed by dropping it.

async def test_update_where_with_or_is_refused(engine):
    set_user_context(_ADMIN)
    params = {"data": {"priority": 9}, "where": {"status": "open", "or": [{"priority": 1}]}}
    with pytest.raises(ValidationError, match="only available on GraphQL fetch and search"):
        await engine.update("or_tasks", params["where"], params["data"])


async def test_restore_where_with_or_is_refused(engine):
    set_user_context(_ADMIN)
    params = {"data": {"priority": 9}, "where": {"name": "beta", "or": [{"priority": 1}]}}
    with pytest.raises(ValidationError, match="only available on GraphQL fetch and search"):
        await engine.restore("or_tasks", params["where"], params["data"])


async def test_delete_with_or_groups_is_refused(engine):
    set_user_context(_ADMIN)
    with pytest.raises(ValidationError, match="only available on GraphQL fetch and search"):
        await engine.delete("or_tasks", {"or_groups": [{"status": "open"}]})


# Security: an alternative cannot read a field the role may not, and a value stays a parameter.

async def test_an_alternative_on_an_unreadable_field_is_refused(engine):
    set_user_context(_OWNER)
    with pytest.raises(PermissionDenied):
        await engine.fetch("or_tasks", or_groups=[{"status": "open"}, {"secret": "x"}])


async def test_graphql_alternative_on_an_unreadable_field_is_refused(engine):
    set_user_context(_OWNER)
    with pytest.raises(PermissionDenied):
        await engine.graphql({"query": '{ or_tasks(or: [{status: {eq: "open"}}, {secret: {eq: "x"}}]) { name } }'})


async def test_a_value_with_sql_in_it_is_compared_as_text(engine):
    assert await _fetch(engine, {"or_groups": [{"status": "open' OR '1'='1"}]}) == []

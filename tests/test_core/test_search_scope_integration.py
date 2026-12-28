# SPDX-License-Identifier: Apache-2.0
"""Search where it should work. The model has an owner row condition, an
admin-only field, a searchable body. PostgreSQL answered 500 for a user's REST search,
GraphQL search answered 403 "No searchable fields", and so did an admin aggregate.

Requires ``KIRAK_INTEGRATION=1`` and live MySQL + Postgres (``tests/docker-compose.yml``); SQLite is a temporary file.
"""
from __future__ import annotations

import os

import pytest
import pytest_asyncio

from kirak.cli.ddl import generate_create_table
from kirak.core.context import set_user_context
from kirak.core.database.factory import create_database_driver
from kirak.core.engine import CrudEngine
from kirak.core.exceptions import KirakException
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

_OWNER, _OTHER = 1, 2
_USER = {"id": _OWNER, "user_id": _OWNER, "role": "user", "token": None}
_ADMIN = {"id": 99, "user_id": 99, "role": "admin", "token": None}
_OWN = [{"role": "user", "condition": "owner_id = {user_id}"}, {"role": "admin"}]
MODELS = {
    "lt23_notes": {
        "table": "lt23_notes", "id_type": "integer",
        "schema": {
            "body": {"type": "string", "searchable": True},
            "score": {"type": "integer"},
            "owner_id": {"type": "integer"},
        },
        "access": {"fetch": _OWN, "search": _OWN, "create": [{"role": "*"}],
                   "fields": {"score": {"read": ["admin"]}}},
    },
}
_NOTES = [("tag one", 1, _OWNER), ("plain", 2, _OWNER), ("tag two", 3, _OTHER)]


@pytest_asyncio.fixture(params=ENGINES)
async def engine(request, tmp_path_factory):
    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory))
    await db.connect()

    async def execute(*statements):
        async with db.acquire() as conn:
            async with conn.cursor() as cur:
                for statement in statements:
                    await cur.execute(statement)

    drop = "DROP TABLE IF EXISTS lt23_notes"
    await execute(drop, generate_create_table("lt23_notes", MODELS["lt23_notes"], request.param))
    crud = CrudEngine(models=MODELS, db_pool=db, auth=None)
    set_user_context(_ADMIN)
    for body, score, owner in _NOTES:
        await crud.create("lt23_notes", {"body": body, "score": score, "owner_id": owner})
    try:
        yield crud
    finally:
        await execute(drop)
        await db.disconnect()


async def _search(engine, user, params):
    set_user_context(user)
    result = await engine.search("lt23_notes", "tag", **params)
    return sorted(row["id"] for row in result["data"])


async def _graphql(engine, user, query):
    set_user_context(user)
    result = await engine.graphql({"query": query})
    assert "errors" not in result, result
    return result["data"]


@pytest.mark.parametrize("params", [{}, {"select": "id"}, {"select": "id,body"}])
async def test_rest_search_under_a_row_condition(engine, params):
    assert await _search(engine, _USER, params) == [1]


async def test_rest_search_selecting_only_the_id_as_admin(engine):
    assert await _search(engine, _ADMIN, {"select": "id"}) == [1, 3]


@pytest.mark.parametrize("user, ids", [(_USER, [1]), (_ADMIN, [1, 3])])
async def test_graphql_search_selecting_only_the_id(engine, user, ids):
    data = await _graphql(engine, user, '{ lt23_notes(search: "tag") { id } }')
    assert sorted(row["id"] for row in data["lt23_notes"]) == ids


async def test_graphql_search_selecting_the_admin_only_field(engine):
    data = await _graphql(engine, _ADMIN, '{ lt23_notes(search: "tag") { id score } }')
    assert sorted(row["score"] for row in data["lt23_notes"]) == [1, 3]


@pytest.mark.parametrize("user, count", [(_USER, 1), (_ADMIN, 2)])
async def test_graphql_aggregate_with_search(engine, user, count):
    data = await _graphql(engine, user, '{ lt23_notes_aggregate(search: "tag") { count } }')
    assert data["lt23_notes_aggregate"]["count"] == count


async def test_graphql_aggregate_without_search(engine):
    data = await _graphql(engine, _ADMIN, "{ lt23_notes_aggregate { count max { score } } }")
    assert data["lt23_notes_aggregate"] == {"count": 3, "max_score": 3}

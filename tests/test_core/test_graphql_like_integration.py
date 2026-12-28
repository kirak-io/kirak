# SPDX-License-Identifier: Apache-2.0
"""GraphQL `like` / `ilike` match the same rows whether or not the query selects a
relationship. The join path did not wrap a bare value in `%` (an exact match instead of
contains) and wrote `ILIKE`, which MySQL and SQLite do not have.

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
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

_ADMIN = {"id": 99, "user_id": 99, "role": "admin", "token": None}
_ALL = [{"role": "*"}]
MODELS = {
    "lt24_people": {
        "table": "lt24_people", "id_type": "integer", "schema": {"name": {"type": "string"}},
        "access": {"fetch": _ALL, "create": _ALL},
    },
    "lt24_notes": {
        "table": "lt24_notes", "id_type": "integer",
        "schema": {
            "body": {"type": "string"},
            "owner_id": {"type": "integer", "foreign_key": True,
                         "relationship": {"model": "lt24_people", "foreign_key": "id"}},
        },
        "access": {"fetch": _ALL, "search": _ALL, "create": _ALL},
    },
}
_JOINS = ["", " owner_id { name }"]


@pytest_asyncio.fixture(params=ENGINES)
async def engine(request, tmp_path_factory):
    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory))
    await db.connect()

    async def execute(*statements):
        async with db.acquire() as conn:
            async with conn.cursor() as cur:
                for statement in statements:
                    await cur.execute(statement)

    drops = [f"DROP TABLE IF EXISTS {name}" for name in MODELS]
    await execute(*drops, *(generate_create_table(name, config, request.param) for name, config in MODELS.items()))
    crud = CrudEngine(models=MODELS, db_pool=db, auth=None)
    set_user_context(_ADMIN)
    await crud.create("lt24_people", {"name": "Ann"})
    for body in ("tag one", "Tag two", "other"):
        await crud.create("lt24_notes", {"body": body, "owner_id": 1})
    try:
        yield crud
    finally:
        await execute(*drops)
        await db.disconnect()


async def _bodies(engine, condition, join):
    set_user_context(_ADMIN)
    result = await engine.graphql({"query": f"{{ lt24_notes(body: {condition}) {{ body{join} }} }}"})
    assert "errors" not in result, result
    return sorted(row["body"] for row in result["data"]["lt24_notes"])


@pytest.mark.parametrize("join", _JOINS)
async def test_like_without_a_wildcard_is_a_contains_match(engine, join):
    assert await _bodies(engine, '{ like: "ag o" }', join) == ["tag one"]


@pytest.mark.parametrize("join", _JOINS)
async def test_like_with_a_wildcard_is_used_as_given(engine, join):
    assert await _bodies(engine, '{ like: "%one" }', join) == ["tag one"]


@pytest.mark.parametrize("join", _JOINS)
async def test_ilike_ignores_case(engine, join):
    assert await _bodies(engine, '{ ilike: "TAG" }', join) == ["Tag two", "tag one"]


@pytest.mark.parametrize("condition, count", [('{ like: "ag o" }', 1), ('{ ilike: "TAG" }', 2)])
async def test_an_aggregate_matches_like_a_query(engine, condition, count):
    set_user_context(_ADMIN)
    result = await engine.graphql({"query": f"{{ lt24_notes_aggregate(body: {condition}) {{ count }} }}"})
    assert "errors" not in result, result
    assert result["data"]["lt24_notes_aggregate"]["count"] == count

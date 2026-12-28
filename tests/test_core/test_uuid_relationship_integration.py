# SPDX-License-Identifier: Apache-2.0
"""A uuid field that references a model with id_type "uuid" joins on every database.
PostgreSQL made the id CHAR(36) and the field UUID, so the join answered 500
(operator does not exist: uuid = character).

Requires ``KIRAK_INTEGRATION=1`` and live MySQL + Postgres (``tests/docker-compose.yml``); SQLite is a temporary file.
"""
from __future__ import annotations

import os

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from kirak.cli.ddl import generate_create_table
from kirak.core.context import set_user_context
from kirak.core.database.factory import create_database_driver
from kirak.core.engine import CrudEngine
from kirak.kirak_instance import _register_exception_handlers
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

_ALL = [{"role": "*"}]
MODELS = {
    "uuid_parents": {
        "table": "uuid_parents", "id_type": "uuid",
        "schema": {"name": {"type": "string"}},
        "access": {"fetch": _ALL, "create": _ALL},
    },
    "uuid_children": {
        "table": "uuid_children",
        "schema": {
            "title": {"type": "string"},
            "parent_id": {"type": "uuid", "foreign_key": True,
                          "relationship": {"model": "uuid_parents", "foreign_key": "id"}},
        },
        "access": {"fetch": _ALL, "create": _ALL},
    },
}


@pytest_asyncio.fixture(params=ENGINES)
async def setup(request, tmp_path_factory):
    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory))
    await db.connect()

    async def execute(*statements):
        async with db.acquire() as conn:
            async with conn.cursor() as cur:
                for statement in statements:
                    await cur.execute(statement)

    drops = ["DROP TABLE IF EXISTS uuid_children", "DROP TABLE IF EXISTS uuid_parents"]
    await execute(*drops, *(generate_create_table(name, config, request.param) for name, config in MODELS.items()))
    engine = CrudEngine(models=MODELS, db_pool=db, auth=None)
    set_user_context({"role": "admin", "user_id": 1, "token": None})
    parent = (await engine.create("uuid_parents", {"name": "Parent"}))["data"]
    await engine.create("uuid_children", {"title": "Child", "parent_id": parent["id"]})
    app = FastAPI()
    _register_exception_handlers(app)
    app.include_router(engine.router())
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            yield c, parent["id"]
    finally:
        await execute(*drops)
        await db.disconnect()


async def test_graphql_joins_the_parent(setup):
    client, parent_id = setup
    response = await client.post("/graphql", json={"query": "{ uuid_children { title parent_id { id name } } }"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert "errors" not in body, body
    assert body["data"]["uuid_children"] == [{"title": "Child", "parent_id": {"id": parent_id, "name": "Parent"}}]


@pytest.mark.parametrize("query", ["parent_id={id}", "parent_id={upper}", "parent_id__like={id}"])
async def test_a_uuid_field_filters_on_every_database(setup, query):
    client, parent_id = setup
    response = await client.get(f"/uuid_children/fetch?{query.format(id=parent_id, upper=parent_id.upper())}")
    assert response.status_code == 200, response.text
    assert len(response.json()["data"]) == 1


async def test_a_value_that_is_not_a_uuid_is_a_400(setup):
    client, _ = setup
    response = await client.get("/uuid_children/fetch?parent_id=not-a-uuid")
    assert response.status_code == 400 and response.json()["error"] == "VALIDATION_ERROR"

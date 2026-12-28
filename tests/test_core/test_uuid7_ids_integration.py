# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A model with id_type "uuid7" on live MySQL and PostgreSQL (and SQLite): create, bulk create, fetch,
update and destroy by id, and ids that sort in creation order. A model without id_type gets the
same ids, a uuid field joins them (PostgreSQL: UUID = UUID), and LIKE and a bad value filter them safely.

Requires ``KIRAK_INTEGRATION=1`` and live MySQL + Postgres (``tests/docker-compose.yml``); SQLite is a temporary file.
"""
from __future__ import annotations

import os
import uuid

import pytest
import pytest_asyncio

from kirak.cli.ddl import generate_create_table
from kirak.core.context import set_user_context
from kirak.core.database.factory import create_database_driver
from kirak.core.engine import CrudEngine
from kirak.core.exceptions import ValidationError
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

_ACCESS = {op: [{"role": "*"}] for op in ("fetch", "create", "update", "destroy")}
MODELS = {
    "v7_items": {"table": "v7_items", "id_type": "uuid7", "schema": {"name": {"type": "string"}}, "access": _ACCESS},
    # No id_type: the default.
    "v7_people": {"table": "v7_people", "schema": {"name": {"type": "string"}}, "access": _ACCESS},
    "v7_notes": {"table": "v7_notes", "access": _ACCESS, "schema": {
        "body": {"type": "string"},
        "owner_id": {"type": "uuid", "foreign_key": True, "relationship": {"model": "v7_people", "foreign_key": "id"}},
    }},
}
_ADMIN = {"role": "admin", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "token": None}


async def _execute(db, statements):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            for stmt in statements:
                await cur.execute(stmt)


@pytest_asyncio.fixture(params=ENGINES)
async def engine(request, tmp_path_factory):
    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory, pool_max=4))
    await db.connect()
    drop = [f"DROP TABLE IF EXISTS {name}" for name in MODELS]
    await _execute(db, drop + [generate_create_table(name, config, request.param) for name, config in MODELS.items()])
    set_user_context(_ADMIN)
    try:
        yield CrudEngine(models=MODELS, db_pool=db, auth=None)
    finally:
        await _execute(db, drop)
        await db.disconnect()


async def test_ids_are_v7_and_sort_in_creation_order(engine):
    created = [(await engine.create("v7_items", {"name": f"n{i}"}))["data"]["id"] for i in range(5)]
    bulk = (await engine.create("v7_items", [{"name": f"b{i}"} for i in range(20)]))["data"]["inserted_ids"]
    ids = created + bulk
    assert all(uuid.UUID(i).version == 7 for i in ids)
    rows = (await engine.fetch("v7_items", order_by="id", limit=100))["data"]
    assert [r["id"] for r in rows] == ids
    assert [r["name"] for r in rows] == [f"n{i}" for i in range(5)] + [f"b{i}" for i in range(20)]


async def test_fetch_update_and_destroy_by_id(engine):
    item_id = (await engine.create("v7_items", {"name": "a"}))["data"]["id"]
    assert (await engine.fetch("v7_items", {"id": item_id}))["data"][0]["name"] == "a"
    await engine.update("v7_items", {"id": item_id}, {"name": "b"})
    assert (await engine.fetch("v7_items", {"id": item_id}))["data"][0]["name"] == "b"
    await engine.destroy("v7_items", {"id": item_id})
    assert (await engine.fetch("v7_items", {"id": item_id}))["data"] == []


async def test_a_model_without_id_type_gets_v7_ids_a_uuid_field_joins(engine):
    ann = (await engine.create("v7_people", {"name": "Ann"}))["data"]["id"]
    assert uuid.UUID(ann).version == 7
    await engine.create("v7_notes", {"body": "hi", "owner_id": ann.upper()})
    result = await engine.graphql({"query": "{ v7_notes { body owner_id { id name } } }"})
    assert "errors" not in result, result
    assert result["data"]["v7_notes"] == [{"body": "hi", "owner_id": {"id": ann, "name": "Ann"}}]
    assert (await engine.fetch("v7_notes", {"owner_id": ann.upper()}))["data"][0]["owner_id"] == ann


async def test_a_like_filter_matches_a_uuid_column(engine):
    item_id = (await engine.create("v7_items", {"name": "a"}))["data"]["id"]
    rows = (await engine.fetch("v7_items", {"id__like": f"{item_id[:13]}%"}))["data"]
    assert [row["id"] for row in rows] == [item_id]


@pytest.mark.parametrize("where", [{"id": "42"}, {"id__in": ["nope"]}])
async def test_a_value_that_is_not_a_uuid_is_refused_before_the_query(engine, where):
    with pytest.raises(ValidationError):
        await engine.fetch("v7_items", where)

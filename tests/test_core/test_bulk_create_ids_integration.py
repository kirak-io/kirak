# SPDX-License-Identifier: Apache-2.0
"""Bulk create returns the real inserted_ids on MySQL (no RETURNING) as on Postgres,
in the order of the input, and for UUID primary keys on all of them (SQLite too).

On MySQL the ids are computed from the first id and auto_increment_increment: InnoDB
reserves one contiguous block for a multi-row INSERT ... VALUES. The concurrency test checks
that under the default innodb_autoinc_lock_mode 2, where statements interleave.

Requires ``KIRAK_INTEGRATION=1`` and live MySQL + Postgres (``tests/docker-compose.yml``); SQLite is a temporary file.
"""
from __future__ import annotations

import asyncio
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

_ACCESS = {"fetch": [{"role": "*"}], "create": [{"role": "*"}], "destroy": [{"role": "*"}]}
MODELS = {
    "bulk_items": {"table": "bulk_items", "schema": {"name": {"type": "string"}}, "access": _ACCESS},
    "bulk_uuid_items": {"table": "bulk_uuid_items", "id_type": "uuid",
                        "schema": {"name": {"type": "string"}}, "access": _ACCESS},
}
_ADMIN = {"role": "admin", "user_id": 1, "token": None}


async def _execute(db, statements):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            for stmt in statements:
                await cur.execute(stmt)


@pytest_asyncio.fixture(params=ENGINES)
async def engine(request, tmp_path_factory):
    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory, pool_max=12))
    await db.connect()
    tables = [f"DROP TABLE IF EXISTS {name}" for name in MODELS]
    await _execute(db, tables + [generate_create_table(n, c, request.param) for n, c in MODELS.items()])
    set_user_context(_ADMIN)
    try:
        yield CrudEngine(models=MODELS, db_pool=db, auth=None)
    finally:
        await _execute(db, tables)
        await db.disconnect()


async def _names_by_id(engine, model, ids):
    result = await engine.fetch(model, limit=1000)
    names = {row["id"]: row["name"] for row in result["data"]}
    return [names.get(i) for i in ids]


@pytest.mark.parametrize("batch_size", [None, 7])
async def test_inserted_ids_are_the_rows_in_input_order(engine, batch_size):
    names = [f"n{i}" for i in range(25)]
    # batch_size: several INSERT statements
    result = await engine.create("bulk_items", [{"name": n} for n in names], batch_size=batch_size)
    ids = result["data"]["inserted_ids"]
    assert result["data"]["inserted_count"] == 25 and len(ids) == 25
    assert await _names_by_id(engine, "bulk_items", ids) == names


async def test_destroy_by_the_returned_ids_removes_exactly_those_rows(engine):
    await engine.create("bulk_items", [{"name": "keep"}])
    ids = (await engine.create("bulk_items", [{"name": f"x{i}"} for i in range(10)]))["data"]["inserted_ids"]
    await engine.destroy("bulk_items", {"id__in": ids})
    left = (await engine.fetch("bulk_items", limit=100))["data"]
    assert [row["name"] for row in left] == ["keep"]


async def test_uuid_primary_keys(engine):
    result = await engine.create("bulk_uuid_items", [{"name": "a"}, {"name": "b"}])
    ids = result["data"]["inserted_ids"]
    assert len(ids) == 2 and all(len(str(i)) == 36 for i in ids)
    assert await _names_by_id(engine, "bulk_uuid_items", [str(i) for i in ids]) == ["a", "b"]


async def test_concurrent_bulk_creates_get_their_own_ids(engine):
    async def one(worker):
        names = [f"w{worker}r{i}" for i in range(60)]
        result = await engine.create("bulk_items", [{"name": n} for n in names])
        return names, result["data"]["inserted_ids"]

    runs = await asyncio.gather(*(one(w) for w in range(10)))
    stored = {row["id"]: row["name"] for row in (await engine.fetch("bulk_items", limit=1000))["data"]}
    assert len(stored) == 600
    for names, ids in runs:
        assert [stored[i] for i in ids] == names

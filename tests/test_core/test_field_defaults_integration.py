# SPDX-License-Identifier: Apache-2.0
"""A model with {} and [] defaults migrates and creates on every database: the table
from kirak db's DDL, single and bulk creates that leave the fields out, and a row inserted
outside Kirak (the database's own DEFAULT).

Requires ``KIRAK_INTEGRATION=1`` and live MySQL + Postgres (``tests/docker-compose.yml``); SQLite is a temporary file.
"""
from __future__ import annotations

import json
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

_ACCESS = {"fetch": [{"role": "*"}], "create": [{"role": "*"}]}
MODELS = {"default_items": {"table": "default_items", "id_type": "integer", "access": _ACCESS, "schema": {
    "name": {"type": "string", "required": True},
    "settings": {"type": "json", "default": {}},
    "scopes": {"type": "json", "default": ["read"]},
    "tags": {"type": "multiselect", "default": []},
    "note": {"type": "text", "default": "none"},
}}}
EXPECTED = {"settings": {}, "scopes": ["read"], "tags": [], "note": "none"}


async def _execute(db, statements):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            for stmt in statements:
                await cur.execute(stmt)


@pytest_asyncio.fixture(params=ENGINES)
async def engine(request, tmp_path_factory):
    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory))
    await db.connect()
    drop = ["DROP TABLE IF EXISTS default_items"]
    dialect = "postgresql" if request.param == "postgres" else request.param
    await _execute(db, drop + [generate_create_table(n, c, dialect) for n, c in MODELS.items()])
    set_user_context({"role": "admin", "user_id": 1, "token": None})
    try:
        yield CrudEngine(models=MODELS, db_pool=db, auth=None), db
    finally:
        await _execute(db, drop)
        await db.disconnect()


def _decoded(value):
    return json.loads(value) if isinstance(value, str) else value


async def _rows(crud):
    rows = (await crud.fetch("default_items", limit=10, order_by="id"))["data"]
    return {row["name"]: {key: (row[key] if key == "note" else _decoded(row[key])) for key in EXPECTED}
            for row in rows}


async def test_creates_and_outside_inserts_get_the_defaults(engine):
    crud, db = engine
    await crud.create("default_items", {"name": "single"})
    await crud.create("default_items", [{"name": "bulk1"}, {"name": "bulk2"}])
    await _execute(db, ["INSERT INTO default_items (name) VALUES ('outside')"])
    assert await _rows(crud) == {name: EXPECTED for name in ("single", "bulk1", "bulk2", "outside")}

# SPDX-License-Identifier: Apache-2.0
"""A json field holds any JSON value. A scalar, a string, a list, an object or null
written by create, bulk create, update, bulk update or upsert reads back unchanged on every
database; an equality filter finds it; a scalar default is used by Kirak and by the database.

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

_TABLE = "json_values"
_ACCESS = {op: [{"role": "*"}] for op in ("fetch", "create", "update", "upsert")}
MODELS = {_TABLE: {"table": _TABLE, "id_type": "integer", "access": _ACCESS, "schema": {
    "name": {"type": "string", "required": True, "unique": True},
    "value": {"type": "json"},
    "count": {"type": "json", "default": 0},
    "label": {"type": "json", "default": "none"},
}}}
VALUES = {
    "int": 5, "float": 1.5, "string": "hi", "json_text": '{"a": 1}', "empty": "", "true": True,
    "false": False, "list": [1, "a"], "object": {"a": [1, None]}, "empty_object": {}, "null": None,
}
SECOND = {"int": 6, "string": "bye", "true": False, "list": [], "object": {"b": 2}, "null": 0}


async def _execute(db, statements):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            for stmt in statements:
                await cur.execute(stmt)


@pytest_asyncio.fixture(params=ENGINES)
async def engine(request, tmp_path_factory):
    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory))
    await db.connect()
    drop = [f"DROP TABLE IF EXISTS {_TABLE}"]
    dialect = "postgresql" if request.param == "postgres" else request.param
    await _execute(db, drop + [generate_create_table(n, c, dialect) for n, c in MODELS.items()])
    set_user_context({"role": "admin", "user_id": 1, "token": None})
    try:
        yield CrudEngine(models=MODELS, db_pool=db, auth=None), db
    finally:
        await _execute(db, drop)
        await db.disconnect()


async def _rows(crud):
    rows = (await crud.fetch(_TABLE, limit=100, order_by="id"))["data"]
    return {row["name"]: row for row in rows}


def _values(rows, prefix):
    return {name[len(prefix):]: row["value"] for name, row in rows.items() if name.startswith(prefix)}


async def test_every_json_value_reads_back_unchanged(engine):
    crud, _ = engine
    for key, value in VALUES.items():
        await crud.create(_TABLE, {"name": f"one:{key}", "value": value})
    await crud.create(_TABLE, [{"name": f"bulk:{key}", "value": value} for key, value in VALUES.items()])
    for key, value in VALUES.items():
        await crud.upsert(_TABLE, {"name": f"up:{key}"}, {"value": value})
    rows = await _rows(crud)
    for prefix in ("one:", "bulk:", "up:"):
        assert _values(rows, prefix) == VALUES, prefix


async def test_updates_and_bulk_updates_write_json_values(engine):
    crud, _ = engine
    await crud.create(_TABLE, [{"name": f"u:{key}", "value": None} for key in SECOND]
                      + [{"name": f"b:{key}", "value": None} for key in SECOND]
                      + [{"name": f"x:{key}", "value": None} for key in SECOND])
    ids = {name: row["id"] for name, row in (await _rows(crud)).items()}
    for key, value in SECOND.items():
        await crud.update(_TABLE, {"name": f"u:{key}"}, {"value": value})
        await crud.upsert(_TABLE, {"name": f"x:{key}"}, {"value": value})
    await crud.update(_TABLE, data=[{"id": ids[f"b:{key}"], "value": value} for key, value in SECOND.items()])
    rows = await _rows(crud)
    for prefix in ("u:", "b:", "x:"):
        assert _values(rows, prefix) == SECOND, prefix


async def test_an_equality_filter_finds_the_value(engine):
    crud, _ = engine
    await crud.create(_TABLE, [{"name": f"f:{key}", "value": value} for key, value in VALUES.items()])
    for key in ("int", "string", "true", "list"):
        found = (await crud.fetch(_TABLE, {"value": VALUES[key]}))["data"]
        assert [row["name"] for row in found] == [f"f:{key}"], key


async def test_a_scalar_default_is_used_by_kirak_and_by_the_database(engine):
    crud, db = engine
    await crud.create(_TABLE, {"name": "kirak"})
    await _execute(db, [f"INSERT INTO {_TABLE} (name) VALUES ('outside')"])
    rows = await _rows(crud)
    for name in ("kirak", "outside"):
        assert (rows[name]["count"], rows[name]["label"]) == (0, "none"), name

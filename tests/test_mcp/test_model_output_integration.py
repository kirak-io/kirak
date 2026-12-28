# SPDX-License-Identifier: Apache-2.0
"""A model tool's fetch output schema types every record field: real rows from each database,
one with every field set and one with every optional field null, must match it.

Requires ``KIRAK_INTEGRATION=1`` and live MySQL + Postgres (``tests/docker-compose.yml``); SQLite is a temporary file.
"""
from __future__ import annotations

import json
import os

import pytest
import pytest_asyncio
from jsonschema import Draft7Validator

from kirak.cli.ddl import generate_create_table
from kirak.core.context import set_user_context
from kirak.core.database.factory import create_database_driver
from kirak.core.engine import CrudEngine
from kirak.core.model_schemas import model_fields
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

from kirak.mcp.tools import _model_output  # noqa: E402

_ACCESS = {action: [{"role": "*"}] for action in ("fetch", "create", "update")}
_TABLE = "typed_items"
MODELS = {_TABLE: {"table": _TABLE, "soft_delete": True, "access": _ACCESS, "schema": {
    "name": {"type": "string", "required": True},
    "body": {"type": "text"},
    "email": {"type": "email"},
    "ref": {"type": "uuid"},
    "count": {"type": "integer"},
    "ratio": {"type": "float"},
    "price": {"type": "decimal", "precision": 10, "scale": 2},
    "active": {"type": "boolean"},
    "seen_at": {"type": "timestamp"},
    "starts": {"type": "datetime"},
    "day": {"type": "date"},
    "meta": {"type": "json"},
    "doc": {"type": "file"},
    "photo": {"type": "image"},
    "tags": {"type": "multiselect"},
}}}
FULL = {
    "name": "full", "body": "long text", "email": "a@b.c", "ref": "0b7e6d1e-8a5e-4c2b-9f3a-1d2e3f4a5b6c",
    "count": 3, "ratio": 0.5, "price": "12.50", "active": False, "seen_at": "2026-11-26T10:00:00Z",
    "starts": "2026-11-26T11:30:00Z", "day": "2026-11-26", "meta": {"a": [1, 2]}, "doc": "files/a.pdf",
    "photo": "images/b.png", "tags": ["red", "blue"],
}
WHOLE_PRICE = {"name": "whole", "price": "7", "active": True}


async def _execute(db, statements):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            for stmt in statements:
                await cur.execute(stmt)


@pytest_asyncio.fixture(params=ENGINES)
async def crud(request, tmp_path_factory):
    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory))
    await db.connect()
    drop = [f"DROP TABLE IF EXISTS {_TABLE}"]
    dialect = "postgresql" if request.param == "postgres" else request.param
    await _execute(db, drop + [generate_create_table(n, c, dialect) for n, c in MODELS.items()])
    set_user_context({"role": "admin", "user_id": 1, "token": None})
    try:
        yield CrudEngine(models=MODELS, db_pool=db, auth=None)
    finally:
        await _execute(db, drop)
        await db.disconnect()


async def test_fetched_rows_match_the_typed_output_schema(crud):
    await crud.create(_TABLE, FULL)
    await crud.create(_TABLE, WHOLE_PRICE)
    await crud.create(_TABLE, {"name": "empty"})
    response = await crud.fetch(_TABLE, limit=10, order_by="id")
    # As the MCP tool sends it (kirak.mcp.tools envelope_result).
    structured = json.loads(json.dumps(response, default=str))
    schema = _model_output(model_fields(MODELS[_TABLE]), "fetch")

    errors = [f"{'/'.join(map(str, e.absolute_path))}: {e.message}"
              for e in Draft7Validator(schema).iter_errors(structured)]
    assert errors == []
    rows = {row["name"]: row for row in structured["data"]}
    assert rows["full"]["active"] is False and rows["whole"]["active"] is True
    assert rows["full"]["tags"] == ["red", "blue"]
    assert rows["full"]["meta"] == {"a": [1, 2]}
    assert rows["empty"]["count"] is None and rows["empty"]["deleted_at"] is None
    # RFC 3339, which an MCP client checks (format: date-time): in UTC, and named as such.
    assert rows["full"]["seen_at"] == FULL["seen_at"] and rows["full"]["starts"] == FULL["starts"]
    assert rows["full"]["day"] == "2026-11-26"
    assert all(rows[name][field].endswith("Z") for name in rows for field in ("created_at", "updated_at"))


async def test_a_returned_date_time_can_be_sent_back(crud):
    await crud.create(_TABLE, FULL)
    row = (await crud.fetch(_TABLE, {"name": "full"}))["data"][0]
    assert len((await crud.fetch(_TABLE, {"created_at": row["created_at"], "seen_at__lte": row["seen_at"]}))["data"]) == 1
    await crud.update(_TABLE, {"id": row["id"]}, {"starts": row["starts"]})
    assert (await crud.fetch(_TABLE, {"id": row["id"]}))["data"][0]["starts"] == row["starts"]
    found = await crud.graphql({"query": "{ typed_items { starts day } }"})
    assert found["data"]["typed_items"] == [{"starts": FULL["starts"], "day": "2026-11-26"}]

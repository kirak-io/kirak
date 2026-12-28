# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Bulk update of a model with `id_type: "uuid"` on live MySQL, PostgreSQL and SQLite:
each record's id is checked by the model's id type, not with int().

Requires KIRAK_INTEGRATION=1 and tests/docker-compose.yml; skipped otherwise.
"""
from __future__ import annotations

import os
import uuid

import pytest
import pytest_asyncio

from kirak.cli.ddl import generate_create_table
from kirak.core.operations.create import _create
from kirak.core.operations.update import _update
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

MODEL = {
    "table": "bulk_uuid",
    "id_type": "uuid",
    "schema": {"title": {"type": "string", "max_length": 50}},
    "access": {"create": [{"role": "admin"}], "update": [{"role": "admin"}]},
}
ADMIN = {"role": "admin", "user_id": 1, "id": 1}


async def _sql(db, statement):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement)
            return await cur.fetchall() if statement.startswith("SELECT") else None


@pytest_asyncio.fixture(params=ENGINES)
async def engine(request, tmp_path_factory):
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine

    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory))
    await db.connect()
    await _sql(db, "DROP TABLE IF EXISTS bulk_uuid")
    for statement in generate_create_table("bulk_uuid", MODEL, request.param).split(";\n"):
        await _sql(db, statement)
    yield CrudEngine(models={"bulk_uuid": MODEL}, db_pool=db, auth=None)
    await _sql(db, "DROP TABLE IF EXISTS bulk_uuid")
    await db.disconnect()


async def test_bulk_update_by_uuid(engine):
    a = (await _create(engine, "bulk_uuid", {"data": {"title": "a"}}, ADMIN))["data"]["id"]
    b = (await _create(engine, "bulk_uuid", {"data": {"title": "b"}}, ADMIN))["data"]["id"]
    missing = str(uuid.uuid4())
    result = await _update(engine, "bulk_uuid", {"data": [
        {"id": a, "title": "a2"}, {"id": b.upper(), "title": "b2"}, {"id": missing, "title": "x"},
        {"id": "not-a-uuid", "title": "y"}]}, ADMIN)
    data = result["data"]
    assert sorted(data["updated_ids"]) == sorted([a, b])
    assert {f["record"]["id"]: f["error"] for f in data["failed_records"]} == {
        missing: "Record not found or no changes made", "not-a-uuid": "Invalid ID format"}
    rows = {r["id"]: r["title"] for r in await _sql(engine.db, "SELECT id, title FROM bulk_uuid")}
    assert rows == {a: "a2", b: "b2"}

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Against live MySQL, Postgres and SQLite: the create rule's owner field alone is a row.
A model whose other fields only the app writes is created with no data, and gets the owner and
the defaults; a field the caller may not write is still refused.

Requires KIRAK_INTEGRATION=1 and tests/docker-compose.yml running.
"""
from __future__ import annotations

import os

import pytest
import pytest_asyncio

from kirak.cli.ddl import generate_create_table
from kirak.core.context import set_user_context
from kirak.core.exceptions import KirakException
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

TABLE = "sm112_wallets"
_USER = {"id": 7, "user_id": 7, "role": "user", "token": "user-token", "status_code": 200}
_SERVER_SET = {"write": ["admin", "system"]}
MODEL = {
    "table": TABLE,
    "schema": {
        "user_id": {"type": "integer", "required": True},
        "credits": {"type": "integer", "required": True, "default": 0},
        "status": {"type": "string", "default": "inactive"},
    },
    "access": {
        "fetch": [{"role": "user", "condition": "user_id = {user_id}"}],
        "create": [{"role": "user", "condition": "user_id = {user_id}"}],
        "fields": {"user_id": {"write": []}, "credits": _SERVER_SET, "status": _SERVER_SET},
    },
}


async def _sql(db, statement, params=()):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement, params)
            return await cur.fetchall() if statement.lstrip().upper().startswith("SELECT") else None


@pytest_asyncio.fixture(params=ENGINES)
async def app(request, tmp_path_factory):
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine

    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory))
    await db.connect()
    await _sql(db, f"DROP TABLE IF EXISTS {TABLE}")
    for statement in generate_create_table(TABLE, MODEL, request.param).split(";\n"):
        await _sql(db, statement)
    yield CrudEngine(models={TABLE: MODEL}, db_pool=db, auth=None), db
    await _sql(db, f"DROP TABLE IF EXISTS {TABLE}")
    await db.disconnect()


@pytest.mark.asyncio
async def test_the_owner_creates_a_row_with_no_data(app):
    engine, db = app
    set_user_context(_USER)
    await engine.create(TABLE, {})
    rows = await _sql(db, f"SELECT user_id, credits, status FROM {TABLE}")
    assert [(r["user_id"], r["credits"], r["status"]) for r in rows] == [(7, 0, "inactive")]


@pytest.mark.asyncio
async def test_a_field_the_owner_may_not_write_is_still_refused(app):
    engine, db = app
    set_user_context(_USER)
    with pytest.raises(KirakException):
        await engine.create(TABLE, {"credits": 100})
    assert await _sql(db, f"SELECT id FROM {TABLE}") == []

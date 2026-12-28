# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""payments_subscriptions.cancel_at_period_end on live MySQL and PostgreSQL (and SQLite): a new row
reads false, the flag set and cleared reads back as a boolean, and a filter on it finds the row.

Requires ``KIRAK_INTEGRATION=1`` and live MySQL + Postgres (``tests/docker-compose.yml``); SQLite is a temporary file.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import pytest_asyncio

from kirak.cli.ddl import generate_create_table
from kirak.core.context import as_system
from kirak.core.database.factory import create_database_driver
from kirak.core.engine import CrudEngine
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

_MODEL = json.loads((Path(__file__).parents[2] / "kirak" / "payments" / "payments_models.json").read_text())["subscriptions"]
MODELS = {"subscriptions": _MODEL}
TABLE = _MODEL["table"]


async def _execute(db, statements):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            for stmt in statements:
                for part in stmt.split(";\n"):
                    if part.strip():
                        await cur.execute(part)


@pytest_asyncio.fixture(params=ENGINES)
async def engine(request, tmp_path_factory):
    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory, pool_max=4))
    await db.connect()
    drop = [f"DROP TABLE IF EXISTS {TABLE}"]
    await _execute(db, drop + [generate_create_table("subscriptions", _MODEL, request.param)])
    try:
        yield CrudEngine(models=MODELS, db_pool=db, auth=None)
    finally:
        await _execute(db, drop)
        await db.disconnect()


async def _row(engine):
    with as_system():
        return (await engine.fetch("subscriptions", {"subscription_id": "sub_1"}, limit=1))["data"][0]


async def test_the_flag_reads_back_as_a_boolean(engine):
    with as_system():
        await engine.create("subscriptions", {
            "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001",
            "payment_service": "stripe",
            "subscription_id": "sub_1",
            "status": "active",
        })
    assert (await _row(engine))["cancel_at_period_end"] is False
    for value in (True, False):
        with as_system():
            await engine.update("subscriptions", {"subscription_id": "sub_1"}, {"cancel_at_period_end": value})
        assert (await _row(engine))["cancel_at_period_end"] is value


async def test_a_filter_on_the_flag(engine):
    with as_system():
        for sub_id, flag in (("sub_1", True), ("sub_2", False)):
            await engine.create("subscriptions", {
                "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001",
                "payment_service": "stripe",
                "subscription_id": sub_id,
                "status": "active",
                "cancel_at_period_end": flag,
            })
        rows = (await engine.fetch("subscriptions", {"cancel_at_period_end": True}))["data"]
    assert [r["subscription_id"] for r in rows] == ["sub_1"]

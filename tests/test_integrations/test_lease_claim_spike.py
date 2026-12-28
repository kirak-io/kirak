# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""IN0.4 spike: the refresh lease is a CRUD update with `__lt` in `where`. Against live MySQL,
PostgreSQL and SQLite: an update whose lease has not expired claims nothing, and two concurrent
claims on an expired lease give exactly one winner (updated_count == 1).

Requires KIRAK_INTEGRATION=1 and tests/docker-compose.yml running for MySQL / Postgres.
"""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

from kirak.auth.utils.datetime import get_current_utc
from kirak.cli.ddl import generate_create_table
from kirak.core.context import as_system
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

MODEL = "integration_leases"
MODELS = {
    MODEL: {
        "table": MODEL,
        "internal": True,
        "access": {
            "create": [{"role": "system"}],
            "update": [{"role": "system"}],
        },
        "schema": {
            "version": {"type": "integer", "required": True},
            "refresh_lease_until": {"type": "datetime", "required": True},
        },
    }
}
EPOCH = datetime(1970, 1, 1)
LEASE = timedelta(seconds=20)
ROUNDS = 30


async def _sql(db, statement, params=()):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement, params)


@pytest_asyncio.fixture(params=ENGINES)
async def setup(request, tmp_path_factory, monkeypatch):
    """(engine, db) on a fresh integration_leases table."""
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine

    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory, pool_max=4))
    await db.connect()
    await _sql(db, f"DROP TABLE IF EXISTS {MODEL}")
    for statement in generate_create_table(MODEL, MODELS[MODEL], request.param).split(";\n"):
        if statement.strip():
            await _sql(db, statement)
    engine = CrudEngine(models=MODELS, db_pool=db, auth=None)
    yield engine, db
    await _sql(db, f"DROP TABLE IF EXISTS {MODEL}")
    await db.disconnect()


async def _new_row(engine, lease_until: datetime) -> int:
    with as_system():
        created = await engine.create(MODEL, {"version": 1, "refresh_lease_until": lease_until})
    return created["data"]["id"]


async def _claim(engine, row_id: int, now: datetime) -> int:
    """The design's claim: one UPDATE, returns updated_count."""
    with as_system():
        result = await engine.update(MODEL, {
            "id": row_id,
            "version": 1,
            "refresh_lease_until__lt": now,
        }, {"refresh_lease_until": now + LEASE})
    return result["data"]["updated_count"]


@pytest.mark.asyncio
async def test_live_lease_is_not_claimed(setup):
    engine, _ = setup
    now = get_current_utc().replace(tzinfo=None)
    row = await _new_row(engine, now + timedelta(seconds=10))
    assert await _claim(engine, row, now) == 0


@pytest.mark.asyncio
async def test_expired_lease_is_claimed_once_per_round(setup):
    engine, _ = setup
    winners = []
    for _ in range(ROUNDS):
        row = await _new_row(engine, EPOCH)
        now = get_current_utc().replace(tzinfo=None)
        counts = await asyncio.gather(_claim(engine, row, now), _claim(engine, row, now))
        assert sorted(counts) == [0, 1], counts
        winners.append(counts)
    assert len(winners) == ROUNDS

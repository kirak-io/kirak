# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The database rate limiter (one upsert per request) on live MySQL, PostgreSQL and
SQLite, and PostgreSQL connections going back to the pool without asyncpg's reset query.

Requires KIRAK_INTEGRATION=1 and tests/docker-compose.yml; skipped otherwise.
"""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone

import pytest

from kirak.cli.ddl import generate_create_table
from kirak.core.builtin_models import load_builtin_models
from kirak.core.utils.rate_limit import RateLimiter, RateLimitExceeded
from tests.db_engines import ENGINES, connect_config, placeholders

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

_MODEL = load_builtin_models([], {})["kirak_rate_limits"]


async def _run(db, sql, params=()):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(sql, params)
            if sql.lstrip().upper().startswith("SELECT"):
                return await cur.fetchall()
            return None


@pytest.fixture(params=ENGINES)
async def db(request, tmp_path_factory):
    from kirak.core.database.factory import create_database_driver

    driver = create_database_driver(request.param, connect_config(request.param, tmp_path_factory, pool_max=6))
    await driver.connect()
    driver.engine = request.param
    await _run(driver, "DROP TABLE IF EXISTS kirak_rate_limits")
    for statement in generate_create_table("kirak_rate_limits", _MODEL, request.param).split(";\n"):
        await _run(driver, statement)
    try:
        yield driver
    finally:
        await _run(driver, "DROP TABLE IF EXISTS kirak_rate_limits")
        await driver.disconnect()


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _set_window(db, key, count, started):
    ph = placeholders(db.engine, 3).split(", ")
    await _run(db, f"UPDATE kirak_rate_limits SET count = {ph[0]}, window_start = {ph[1]} WHERE "
                   f"{db.dialect.quote_identifier('key')} = {ph[2]}", (count, started, key))


async def test_concurrent_requests_never_exceed_the_limit(db):
    limiter = RateLimiter(db, max_requests=5, window_seconds=60)
    outcomes = await asyncio.gather(*(limiter.check("k") for _ in range(8)), return_exceptions=True)
    allowed = sorted(o[0] for o in outcomes if isinstance(o, tuple))
    assert all(isinstance(o, (tuple, RateLimitExceeded)) for o in outcomes)
    assert await _run(db, "SELECT count FROM kirak_rate_limits") == [{"count": 8}]  # no lost update
    if db.engine == "mysql":
        # The count is read back after the upsert, so it can include a concurrent request's
        # increment: one may be refused near the limit (and two may report the same remaining),
        # never one too many admitted.
        assert 1 <= len(allowed) <= 5
    else:
        assert allowed == [0, 1, 2, 3, 4]


async def test_keys_are_counted_separately(db):
    limiter = RateLimiter(db, max_requests=1, window_seconds=60)
    await limiter.check("a")
    assert (await limiter.check("b"))[0] == 0
    with pytest.raises(RateLimitExceeded):
        await limiter.check("a")


async def test_an_expired_window_starts_again(db):
    limiter = RateLimiter(db, max_requests=3, window_seconds=60)
    await limiter.check("k")
    await _set_window(db, "k", 99, _now() - timedelta(seconds=61))
    before = _now()
    remaining, reset_ts = await limiter.check("k")
    assert remaining == 2
    assert reset_ts >= int((before + timedelta(seconds=60)).replace(tzinfo=timezone.utc).timestamp())


async def test_a_refused_request_is_told_when_the_window_ends(db):
    limiter = RateLimiter(db, max_requests=3, window_seconds=60)
    await limiter.check("k")
    await _set_window(db, "k", 3, _now() - timedelta(seconds=50))
    with pytest.raises(RateLimitExceeded) as exc_info:
        await limiter.check("k")
    assert 8 <= exc_info.value.retry_after <= 10


async def test_postgres_release_rolls_back_an_open_transaction(tmp_path_factory):
    """With the reset query skipped, asyncpg still rolls back a transaction left open."""
    from kirak.core.database.factory import create_database_driver

    db = create_database_driver("postgres", connect_config("postgres", tmp_path_factory, pool_max=1))
    await db.connect()
    try:
        await _run(db, "DROP TABLE IF EXISTS reset_probe")
        await _run(db, "CREATE TABLE reset_probe (slug TEXT)")
        async with db.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute("BEGIN")
                await cur.execute("INSERT INTO reset_probe (slug) VALUES ('left open')")
        assert await _run(db, "SELECT slug FROM reset_probe") == []
    finally:
        await _run(db, "DROP TABLE IF EXISTS reset_probe")
        await db.disconnect()

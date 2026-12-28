# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Claiming a job and a cron slot against a real database.

The scheduler's one guarantee is that a job runs on exactly one worker, and it rests on what
the database does with concurrent writes, not on Kirak's logic: PostgreSQL claims a job with
SELECT ... FOR UPDATE SKIP LOCKED inside a transaction, and a cron slot with
INSERT ... ON CONFLICT DO UPDATE ... WHERE, reading `rowcount` to tell the winner. The unit
tests drive a fake pool with hand-written rowcounts (test_database_backend.py, test_cron_lock.py),
which checks the SQL and the branch taken but never that the server behaves as assumed; the
SQLite tests (test_dequeue_no_transactions.py, test_cron_claim_one_statement.py) run the
no-transaction path on one connection, where asyncio.gather cannot really race. Here the claims
run over a real pool, so the workers hold separate connections and genuinely compete.

Requires ``KIRAK_INTEGRATION=1`` and live MySQL + Postgres (``tests/docker-compose.yml``);
SQLite is a temporary file. That compose file publishes MySQL on 3307, which a local Kirak
Studio stack also uses; start the MySQL elsewhere and point ``TEST_MYSQL_PORT`` at it when the
port is taken, rather than stopping the other database.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

from kirak.cli.ddl import generate_create_table
from kirak.scheduler.backends.database import LEASE_EXPIRED_ERROR, LEASE_MARGIN_SECONDS, DatabaseBackend
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

_MODELS = json.loads(
    (Path(__file__).parents[2] / "kirak" / "scheduler" / "scheduler_models.json").read_text()
)
_TABLES = ("scheduler_jobs", "scheduler_cron_locks")
_JOB_TIMEOUT = 60
# One connection per worker, so the claims below are concurrent on the server and not queued
# behind one connection.
_POOL_MAX = 8
_SLOT = 1_800_000_000


async def _execute(db, statements):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            for statement in statements:
                await cur.execute(statement)


@pytest_asyncio.fixture(params=ENGINES)
async def backend(request, tmp_path_factory):
    """A connected DatabaseBackend on fresh scheduler tables of a real database."""
    from kirak.core.database.factory import create_database_driver

    engine = request.param
    db = create_database_driver(engine, connect_config(engine, tmp_path_factory, pool_max=_POOL_MAX))
    await db.connect()
    create = [f"DROP TABLE IF EXISTS {table}" for table in _TABLES]
    for table in _TABLES:
        create.extend(generate_create_table(table, _MODELS[table], engine).split(";\n"))
    await _execute(db, create)

    scheduler = SimpleNamespace(
        db=db, config=SimpleNamespace(job_timeout=_JOB_TIMEOUT, job_retention_days=7, poll_interval=1))
    made = DatabaseBackend({}, scheduler)
    await made.connect()
    made.engine = engine
    try:
        yield made
    finally:
        await _execute(db, [f"DROP TABLE IF EXISTS {table}" for table in reversed(_TABLES)])
        await db.disconnect()


async def _rows(backend):
    async with backend._pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT id, status, attempts, error FROM scheduler_jobs")
            return await cur.fetchall()


# ---------------------------------------------------------------------------
# Claiming a job
# ---------------------------------------------------------------------------

async def test_concurrent_workers_never_claim_the_same_job(backend):
    ids = {await backend.enqueue("t", {"n": n}, run_at=0) for n in range(5)}

    claimed = await asyncio.gather(*(backend.dequeue("default") for _ in range(7)))

    jobs = [job for job in claimed if job is not None]
    got = [str(job.id) for job in jobs]
    # The guarantee is that no job is handed out twice, which is what a duplicate charge or a
    # duplicate email would come from. It is NOT that every free job is claimed in one round:
    # on MySQL a poll can come back empty while a job is still pending, because SKIP LOCKED
    # skips the rows the scan has locked and the LIMIT 1 then finds nothing. Whatever is left
    # stays pending for the next poll, which the test below shows.
    assert len(got) == len(set(got)), f"a job was claimed twice: {got}"
    assert set(got) <= ids
    assert all(job.attempts == 1 for job in jobs)
    statuses = {str(row["id"]): row["status"] for row in await _rows(backend)}
    assert all(statuses[tid] == "running" for tid in got)
    assert all(statuses[tid] == "pending" for tid in ids - set(got))


async def test_the_jobs_contention_left_behind_are_claimed_by_a_later_poll(backend):
    ids = {await backend.enqueue("t", {}, run_at=0) for _ in range(5)}

    got: set = set()
    for _ in range(len(ids)):
        claimed = await asyncio.gather(*(backend.dequeue("default") for _ in range(7)))
        got |= {str(job.id) for job in claimed if job is not None}
        if got == ids:
            break

    assert got == ids
    assert {row["status"] for row in await _rows(backend)} == {"running"}


async def test_more_workers_than_jobs_claim_one_each(backend):
    await backend.enqueue("only", {}, run_at=0)

    claimed = await asyncio.gather(*(backend.dequeue("default") for _ in range(_POOL_MAX)))

    assert len([job for job in claimed if job is not None]) == 1


async def test_the_claim_takes_priority_then_run_at_and_skips_jobs_not_due(backend):
    later = await backend.enqueue("later", {}, run_at=2_000_000_000)
    low = await backend.enqueue("low", {}, run_at=0)
    high = await backend.enqueue("high", {}, run_at=10, priority=5)

    first, second, third = [await backend.dequeue("default") for _ in range(3)]

    assert (str(first.id), str(second.id), third) == (high, low, None)
    assert {str(row["id"]): row["status"] for row in await _rows(backend)}[later] == "pending"


async def test_other_queues_are_left_alone(backend):
    await backend.enqueue("t", {}, run_at=0, queue="emails")

    assert await backend.dequeue("default") is None
    assert (await backend.dequeue("emails")).task == "t"


async def test_a_retried_job_counts_its_attempts_and_the_payload_round_trips(backend):
    # The payload is JSON in a text column on every engine, so a real driver has to give back
    # what was stored (asyncpg returns str, not dict, which a mock would never show).
    await backend.enqueue("t", {"k": "v", "n": 1, "deep": {"a": [1, 2]}}, run_at=0)
    job = await backend.dequeue("default")
    await backend.nack(job.id, "boom", retry_at=0)

    again = await backend.dequeue("default")

    assert again.id == job.id and again.attempts == 2
    assert again.payload == {"k": "v", "n": 1, "deep": {"a": [1, 2]}}


# ---------------------------------------------------------------------------
# The lease, and recovering a job whose worker died
# ---------------------------------------------------------------------------

async def test_a_claim_sets_the_lease_to_job_timeout_plus_margin(backend):
    await backend.enqueue("t", {}, run_at=0)
    before = int(time.time())

    await backend.dequeue("default")

    async with backend._pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT lease_until FROM scheduler_jobs")
            lease_until = (await cur.fetchone())["lease_until"]
    expected = _JOB_TIMEOUT + LEASE_MARGIN_SECONDS
    assert before + expected <= lease_until <= int(time.time()) + expected


async def test_an_expired_lease_with_attempts_left_is_claimed_again(backend):
    await backend.enqueue("t", {}, run_at=0)
    job = await backend.dequeue("default")
    await _execute(backend._pool, ["UPDATE scheduler_jobs SET lease_until = 1 WHERE status = 'running'"])

    assert await backend.reset_stale("default") == 1

    again = await backend.dequeue("default")
    assert again.id == job.id and again.attempts == 2


async def test_an_expired_lease_out_of_attempts_fails(backend):
    await backend.enqueue("t", {}, run_at=0, max_attempts=1)
    await backend.dequeue("default")
    await _execute(backend._pool, ["UPDATE scheduler_jobs SET lease_until = 1 WHERE status = 'running'"])

    assert await backend.reset_stale("default") == 1

    row = (await _rows(backend))[0]
    assert (row["status"], row["error"]) == ("failed", LEASE_EXPIRED_ERROR)
    assert await backend.dequeue("default") is None


async def test_a_live_lease_is_not_reset(backend):
    await backend.enqueue("t", {}, run_at=0)
    await backend.dequeue("default")

    assert await backend.reset_stale("default") == 0
    assert {row["status"] for row in await _rows(backend)} == {"running"}


# ---------------------------------------------------------------------------
# Claiming a cron slot
# ---------------------------------------------------------------------------

async def test_one_winner_per_cron_slot(backend):
    # On PostgreSQL and SQLite this is INSERT ... ON CONFLICT (name) DO UPDATE ... WHERE, so it
    # also proves the generated table really has the unique index the upsert names.
    results = await asyncio.gather(*(backend.try_acquire_cron_lock("tick_a", slot=_SLOT) for _ in range(5)))

    assert results.count(True) == 1


async def test_the_next_cron_slot_is_claimed_again(backend):
    assert await backend.try_acquire_cron_lock("tick_a", slot=_SLOT) is True
    assert await backend.try_acquire_cron_lock("tick_a", slot=_SLOT) is False
    assert await backend.try_acquire_cron_lock("tick_a", slot=_SLOT + 60) is True


async def test_two_crons_do_not_block_each_other(backend):
    assert await backend.try_acquire_cron_lock("tick_a", slot=_SLOT) is True
    assert await backend.try_acquire_cron_lock("tick_b", slot=_SLOT) is True

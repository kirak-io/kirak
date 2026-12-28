# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The database scheduler backend on a database without transactions (tests/no_transaction_db.py,
as D1): a job is claimed in one statement, so workers never claim the same job."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from kirak.cli.ddl import generate_create_table
from kirak.core.builtin_models import load_builtin_models
from kirak.scheduler.backends.database import LEASE_MARGIN_SECONDS, DatabaseBackend
from tests import no_transaction_db


@pytest.fixture
async def backend(tmp_path):
    db = no_transaction_db.driver(tmp_path / "db.sqlite")
    await db.connect()
    models = load_builtin_models(["scheduler"], {})
    async with db.acquire() as conn:
        for name in ("scheduler_jobs", "scheduler_cron_locks"):
            for statement in generate_create_table(name, models[name], "sqlite").split(";\n"):
                await conn.execute(statement)
    scheduler = SimpleNamespace(db=db, config=SimpleNamespace(job_timeout=60, job_retention_days=7, poll_interval=1))
    backend = DatabaseBackend({}, scheduler)
    await backend.connect()
    yield backend
    await db.disconnect()


async def _rows(backend):
    async with backend._pool.acquire() as conn:
        cur = await conn.execute("SELECT id, status, attempts FROM scheduler_jobs ORDER BY id")
        return await cur.fetchall()


async def test_workers_never_claim_the_same_job(backend):
    ids = {await backend.enqueue("t", {"n": n}, run_at=0) for n in range(5)}

    claimed = await asyncio.gather(*(backend.dequeue("default") for _ in range(7)))

    jobs = [job for job in claimed if job is not None]
    assert sorted(str(job.id) for job in jobs) == sorted(ids)
    assert all(job.attempts == 1 and job.task == "t" for job in jobs)
    assert {row["status"] for row in await _rows(backend)} == {"running"}


async def test_the_claim_takes_priority_then_run_at_and_skips_jobs_not_due(backend):
    later = await backend.enqueue("later", {}, run_at=2_000_000_000)
    low = await backend.enqueue("low", {}, run_at=0)
    high = await backend.enqueue("high", {}, run_at=10, priority=5)

    first, second, third = [await backend.dequeue("default") for _ in range(3)]

    assert (str(first.id), str(second.id), third) == (high, low, None)
    assert {str(r["id"]): r["status"] for r in await _rows(backend)}[later] == "pending"


async def test_a_retried_job_counts_its_attempts_and_payload_round_trips(backend):
    await backend.enqueue("t", {"k": "v"}, run_at=0)
    job = await backend.dequeue("default")
    await backend.nack(job.id, "boom", retry_at=0)

    again = await backend.dequeue("default")

    assert again.id == job.id and again.attempts == 2 and again.payload == {"k": "v"}


async def test_other_queues_are_left_alone(backend):
    await backend.enqueue("t", {}, run_at=0, queue="emails")

    assert await backend.dequeue("default") is None
    assert (await backend.dequeue("emails")).task == "t"


async def test_a_claim_sets_the_lease_to_job_timeout_plus_margin(backend):
    await backend.enqueue("t", {}, run_at=0)
    before = int(time.time())

    job = await backend.dequeue("default")

    async with backend._pool.acquire() as conn:
        cur = await conn.execute(f"SELECT lease_until FROM scheduler_jobs WHERE id = '{job.id}'")
        lease_until = (await cur.fetchone())["lease_until"]
    expected = backend.scheduler.config.job_timeout + LEASE_MARGIN_SECONDS
    assert before + expected <= lease_until <= int(time.time()) + expected

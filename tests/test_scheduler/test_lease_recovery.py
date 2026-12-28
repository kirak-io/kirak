# SPDX-License-Identifier: Apache-2.0
"""Lease recovery on the database backend: a job whose worker died is retried after
its lease expires, and fails once it has used all its attempts. Runs on the no-transaction
SQLite driver, the same path a D1 database takes."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from kirak.cli.ddl import generate_create_table
from kirak.core.builtin_models import load_builtin_models
from kirak.scheduler.backends.database import LEASE_EXPIRED_ERROR, DatabaseBackend
from kirak.scheduler.scheduler import sign_job_payload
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


async def _expire_lease(backend, job_id):
    async with backend._pool.acquire() as conn:
        await conn.execute(f"UPDATE scheduler_jobs SET lease_until = 0 WHERE id = '{job_id}'")


async def _row(backend, job_id):
    async with backend._pool.acquire() as conn:
        cur = await conn.execute(f"SELECT status, error FROM scheduler_jobs WHERE id = '{job_id}'")
        return await cur.fetchone()


async def test_a_live_job_is_not_reset(backend):
    job_id = await backend.enqueue("t", sign_job_payload("t", {}), run_at=0)
    await backend.dequeue("default")

    assert await backend.reset_stale("default") == 0
    assert (await _row(backend, job_id))["status"] == "running"


async def test_a_job_killed_once_is_retried_after_its_lease_expires(backend):
    job_id = await backend.enqueue("t", sign_job_payload("t", {}), run_at=0)
    await backend.dequeue("default")
    await _expire_lease(backend, job_id)

    assert await backend.reset_stale("default") == 1
    again = await backend.dequeue("default")

    assert (str(again.id), again.attempts) == (job_id, 2)


async def test_a_job_killed_on_every_run_fails_after_max_attempts(backend):
    job_id = await backend.enqueue("t", sign_job_payload("t", {}), run_at=0, max_attempts=3)

    for attempt in range(1, 4):
        job = await backend.dequeue("default")
        assert job.attempts == attempt
        await _expire_lease(backend, job_id)
        await backend.reset_stale("default")

    row = await _row(backend, job_id)
    assert (row["status"], row["error"]) == ("failed", LEASE_EXPIRED_ERROR)
    assert await backend.dequeue("default") is None


async def test_a_running_job_with_no_lease_is_reset(backend):
    # A row claimed before lease_until existed has NULL there; it must not stay 'running' forever.
    job_id = await backend.enqueue("t", sign_job_payload("t", {}), run_at=0)
    await backend.dequeue("default")
    async with backend._pool.acquire() as conn:
        await conn.execute(f"UPDATE scheduler_jobs SET lease_until = NULL WHERE id = '{job_id}'")

    assert await backend.reset_stale("default") == 1
    assert (await _row(backend, job_id))["status"] == "pending"


async def test_a_running_job_with_no_lease_and_no_attempts_left_fails(backend):
    job_id = await backend.enqueue("t", sign_job_payload("t", {}), run_at=0, max_attempts=1)
    await backend.dequeue("default")
    async with backend._pool.acquire() as conn:
        await conn.execute(f"UPDATE scheduler_jobs SET lease_until = NULL WHERE id = '{job_id}'")

    await backend.reset_stale("default")
    row = await _row(backend, job_id)
    assert (row["status"], row["error"]) == ("failed", LEASE_EXPIRED_ERROR)


@pytest.mark.parametrize("dialect", ["mysql", "postgresql", "sqlite"])
def test_the_lease_column_is_in_the_jobs_table_on_every_dialect(dialect):
    # Migrations are generated from this DDL, so a dialect without the column would
    # leave its database unable to hold a lease.
    models = load_builtin_models(["scheduler"], {})
    ddl = generate_create_table("scheduler_jobs", models["scheduler_jobs"], dialect)

    assert "lease_until" in ddl

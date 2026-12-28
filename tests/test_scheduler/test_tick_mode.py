# SPDX-License-Identifier: Apache-2.0
"""Tick mode (scheduler.mode = "tick"): the worker's fire_due_crons, run_once and start (K2-K4).

The database backend runs for real on the no-transaction SQLite driver; the scheduler facade is a mock.
"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kirak.cli.ddl import generate_create_table
from kirak.core.builtin_models import load_builtin_models
from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.core.manifest import SCHEDULER_MODE_LOOPS, SCHEDULER_MODE_TICK
from kirak.scheduler.backends.database import DatabaseBackend
from kirak.scheduler.scheduler import SchedulerModule, sign_job_payload
from kirak.scheduler.worker import Worker
from tests import no_transaction_db

JOB_TIMEOUT = 60


@pytest.fixture
async def backend(tmp_path):
    db = no_transaction_db.driver(tmp_path / "db.sqlite")
    await db.connect()
    models = load_builtin_models(["scheduler"], {})
    async with db.acquire() as conn:
        for name in ("scheduler_jobs", "scheduler_cron_locks"):
            for statement in generate_create_table(name, models[name], "sqlite").split(";\n"):
                await conn.execute(statement)
    scheduler = SimpleNamespace(db=db, config=SimpleNamespace(job_timeout=JOB_TIMEOUT, job_retention_days=7, poll_interval=1))
    backend = DatabaseBackend({}, scheduler)
    await backend.connect()
    yield backend
    await db.disconnect()


def _scheduler(backend, *, crons=None, tasks=None, job_timeout=JOB_TIMEOUT, mode=SCHEDULER_MODE_TICK):
    scheduler = MagicMock()
    scheduler.config = SimpleNamespace(
        mode=mode, job_timeout=job_timeout, retry_backoff=60, concurrency=4,
        default_queue="default", queues=[], poll_interval=1, max_jobs_per_tick=None,
    )
    scheduler._consumed_queues.return_value = ["default"]
    scheduler._backends = {"db": backend}
    scheduler._cron_registry = crons or {}
    scheduler._registry = tasks or {}
    scheduler._cron_providers = {}
    scheduler._cron_queues = {}
    scheduler._providers.default = "db"
    scheduler._get_backend.return_value = backend
    scheduler._database_backend.return_value = None
    scheduler._kirak_instance = None
    scheduler.enqueue = AsyncMock(return_value={})
    scheduler.run_as.return_value = None
    scheduler.run_hooks = AsyncMock(side_effect=lambda model, hook, payload, user: payload)
    return scheduler


def _cron(expr="* * * * *"):
    return {"nightly": (expr, AsyncMock())}


async def _statuses(backend):
    async with backend._pool.acquire() as conn:
        cur = await conn.execute("SELECT id, status FROM scheduler_jobs ORDER BY id")
        return {row["id"]: row["status"] for row in await cur.fetchall()}


# fire_due_crons is shared by the loop and tick

async def test_a_due_cron_fires_once_across_two_concurrent_ticks(backend):
    scheduler = _scheduler(backend, crons=_cron())
    worker = Worker(scheduler)
    await worker.start()

    await asyncio.gather(worker.run_once(5), worker.run_once(5))

    assert scheduler.enqueue.await_count == 1


async def test_fire_due_crons_skips_a_slot_the_process_already_handled(backend):
    scheduler = _scheduler(backend, crons=_cron())
    worker = Worker(scheduler)
    now = int(time.time())

    await worker.fire_due_crons(now, {"nightly": now})

    scheduler.enqueue.assert_not_awaited()


# Tick mode starts no loops

async def test_tick_start_creates_no_tasks_and_still_resets_stale_jobs(backend):
    scheduler = _scheduler(backend, crons=_cron())
    worker = Worker(scheduler)
    await backend.enqueue("t", sign_job_payload("t", {}), run_at=0)
    async with backend._pool.acquire() as conn:
        await conn.execute("UPDATE scheduler_jobs SET status = 'running', lease_until = 0")

    await worker.start()

    assert worker._tasks == []
    assert list((await _statuses(backend)).values()) == ["pending"]


# run_once

async def test_pending_jobs_drain_within_the_budget(backend):
    task = AsyncMock()
    scheduler = _scheduler(backend, tasks={"t": task}, job_timeout=1)
    worker = Worker(scheduler)
    await worker.start()
    for _ in range(3):
        await backend.enqueue("t", sign_job_payload("t", {}), run_at=0)

    await worker.run_once(5)

    assert task.await_count == 3
    assert set((await _statuses(backend)).values()) == {"done"}


async def test_no_job_starts_when_its_timeout_does_not_fit_the_budget(backend):
    task = AsyncMock()
    scheduler = _scheduler(backend, tasks={"t": task}, job_timeout=JOB_TIMEOUT)
    worker = Worker(scheduler)
    await worker.start()
    await backend.enqueue("t", sign_job_payload("t", {}), run_at=0)

    await worker.run_once(5)

    task.assert_not_awaited()
    assert list((await _statuses(backend)).values()) == ["pending"]


async def test_next_due_is_the_pending_run_at_when_no_cron_is_earlier(backend):
    scheduler = _scheduler(backend, job_timeout=JOB_TIMEOUT)
    worker = Worker(scheduler)
    await worker.start()
    run_at = int(time.time()) + 500
    await backend.enqueue("t", sign_job_payload("t", {}), run_at=run_at)

    assert await worker.run_once(0.1) == run_at


async def test_next_due_is_the_earlier_cron_slot(backend):
    scheduler = _scheduler(backend, crons=_cron("* * * * *"), job_timeout=JOB_TIMEOUT)
    worker = Worker(scheduler)
    await worker.start()
    now = int(time.time())
    await backend.enqueue("t", sign_job_payload("t", {}), run_at=now + 500)

    next_due = await worker.run_once(0.1)

    assert now <= next_due <= now + 60


async def test_next_due_is_the_lease_of_a_running_job(backend):
    scheduler = _scheduler(backend, job_timeout=JOB_TIMEOUT)
    worker = Worker(scheduler)
    await worker.start()
    await backend.enqueue("t", sign_job_payload("t", {}), run_at=0)
    now = int(time.time())
    await backend.dequeue("default")  # claimed, so the job is running with a lease

    next_due = await worker.run_once(0.1)

    assert now + JOB_TIMEOUT + 29 <= next_due <= now + JOB_TIMEOUT + 31


async def test_nothing_scheduled_returns_none(backend):
    scheduler = _scheduler(backend)
    worker = Worker(scheduler)
    await worker.start()

    assert await worker.run_once(0.1) is None


async def test_a_provider_without_tick_support_is_refused(backend):
    scheduler = _scheduler(backend)
    scheduler._backends = {"db": MagicMock(SUPPORTS_TICK=False)}
    worker = Worker(scheduler)

    with pytest.raises(ConfigurationError, match="supports loops mode only"):
        await worker.run_once(1)


async def test_tick_start_refuses_a_provider_without_tick_support_before_touching_it(backend):
    scheduler = _scheduler(backend)
    scheduler._backends = {"db": MagicMock(SUPPORTS_TICK=False)}
    worker = Worker(scheduler)

    with pytest.raises(ConfigurationError, match="supports loops mode only"):
        await worker.start()


async def test_module_run_once_refuses_loops_mode():
    module = SchedulerModule()
    assert module.config.mode == SCHEDULER_MODE_LOOPS

    with pytest.raises(ConfigurationError, match=r'scheduler.mode = "tick"'):
        await module.run_once(1)


async def test_module_run_once_refuses_a_module_that_is_not_started():
    module = SchedulerModule()
    module._config = SimpleNamespace(mode=SCHEDULER_MODE_TICK)

    with pytest.raises(KirakException, match="not started"):
        await module.run_once(1)


# A cold start in tick mode fires the latest missed slot once

HOURLY = "0 * * * *"
TOP_OF_HOUR = 1_700_006_400  # a multiple of 3600


async def test_slots_missed_while_down_fire_once_as_the_latest(backend):
    scheduler = _scheduler(backend, crons={"hourly": (HOURLY, AsyncMock())})
    worker = Worker(scheduler)
    back_up = TOP_OF_HOUR + 5 * 3600 + 17  # five hourly slots missed, then the process starts

    await worker.fire_due_crons(back_up, {})
    await worker.fire_due_crons(back_up + 30, {})

    assert scheduler.enqueue.await_count == 1
    assert not await backend.try_acquire_cron_lock("hourly", slot=TOP_OF_HOUR + 5 * 3600)


async def test_a_tick_after_downtime_fires_the_latest_slot_once(backend):
    scheduler = _scheduler(backend, crons={"hourly": (HOURLY, AsyncMock())})
    worker = Worker(scheduler)

    await worker.run_once(1)
    await worker.run_once(1)

    assert scheduler.enqueue.await_count == 1


# tick-mode job_timeout must fit a tick's budget, checked at startup

def test_a_tick_job_timeout_at_the_limit_is_accepted():
    from kirak.scheduler.scheduler import TICK_MAX_JOB_TIMEOUT_S, check_tick_job_timeout

    check_tick_job_timeout(TICK_MAX_JOB_TIMEOUT_S)


def test_a_longer_tick_job_timeout_is_refused():
    from kirak.scheduler.scheduler import TICK_MAX_JOB_TIMEOUT_S, check_tick_job_timeout

    with pytest.raises(ConfigurationError, match=rf"at most {TICK_MAX_JOB_TIMEOUT_S} s"):
        check_tick_job_timeout(TICK_MAX_JOB_TIMEOUT_S + 1)


async def test_tick_start_refuses_a_long_job_timeout_before_connecting_anything():
    module = SchedulerModule()
    module._config = SimpleNamespace(mode=SCHEDULER_MODE_TICK, job_timeout=3600)
    module._connect_backends = AsyncMock()

    with pytest.raises(ConfigurationError, match="job_timeout"):
        await module.start()

    module._connect_backends.assert_not_awaited()

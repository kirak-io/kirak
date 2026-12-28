# SPDX-License-Identifier: Apache-2.0
"""scheduler.max_jobs_per_tick: a tick starts at most that many jobs, whatever the budget left."""
import time
from unittest.mock import AsyncMock

import pytest

from kirak import schemas
from kirak.scheduler.scheduler import sign_job_payload
from kirak.scheduler.worker import Worker
from tests.test_scheduler.test_redis_tick import _redis_backend, _tick_scheduler


def _schema_accepts(value):
    return not list(schemas.iter_errors("manifest", {"scheduler": {"max_jobs_per_tick": value}}))


@pytest.mark.parametrize("value", [1, 50])
def test_the_schema_accepts_a_positive_count(value):
    assert _schema_accepts(value)


@pytest.mark.parametrize("value", [0, -1, 1.5, "2"])
def test_the_schema_rejects_zero_negative_fractions_and_strings(value):
    assert not _schema_accepts(value)


async def _run_tick(cap, jobs):
    backend = _redis_backend()
    task = AsyncMock()
    scheduler = _tick_scheduler({"redis": backend}, task)
    scheduler.config.max_jobs_per_tick = cap
    worker = Worker(scheduler)
    await worker.start()
    now = int(time.time())
    for _ in range(jobs):
        await backend.enqueue("t", sign_job_payload("t", {}), run_at=now)

    await worker.run_once(25.0)

    await backend._client.aclose()
    return task.await_count


async def test_a_tick_stops_at_the_cap_with_jobs_still_due():
    assert await _run_tick(cap=2, jobs=5) == 2


async def test_no_cap_runs_every_due_job_that_fits_the_budget():
    assert await _run_tick(cap=None, jobs=5) == 5

"""run_once: the budget pays for jobs only; housekeeping before the job loop does not use it."""
import asyncio
import time
from unittest.mock import AsyncMock

from kirak.scheduler.scheduler import sign_job_payload
from kirak.scheduler.worker import Worker
from tests.test_scheduler.test_redis_tick import _redis_backend, _tick_scheduler


async def test_slow_housekeeping_does_not_stop_a_job_from_starting():
    backend = _redis_backend()
    task = AsyncMock()
    scheduler = _tick_scheduler({"redis": backend}, task)
    scheduler.config.max_jobs_per_tick = 1
    scheduler.config.job_timeout = 0.1
    worker = Worker(scheduler)
    await worker.start()
    await backend.enqueue("t", sign_job_payload("t", {}), run_at=int(time.time()))

    real_reset = backend.reset_stale

    async def slow_reset(queue="default"):
        await asyncio.sleep(0.25)  # more than the 0.1 s a job needs, but less than the 0.3 s budget
        return await real_reset(queue)

    backend.reset_stale = slow_reset
    await worker.run_once(0.3)

    assert task.await_count == 1
    await backend._client.aclose()

# SPDX-License-Identifier: Apache-2.0
"""Redis as a standalone tick-mode provider, and switching the default provider between database and Redis."""
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kirak.core.manifest import SCHEDULER_MODE_TICK
from kirak.scheduler.backends.base import STALE_GRACE_SECONDS
from kirak.scheduler.scheduler import sign_job_payload
from kirak.scheduler.worker import Worker

JOB_TIMEOUT = 60


def _redis_backend():
    fakeredis = pytest.importorskip("fakeredis")
    pytest.importorskip("lupa")
    from kirak.scheduler.backends.redis import RedisBackend

    backend = object.__new__(RedisBackend)
    backend.config = {"name": "redis"}
    backend.scheduler = SimpleNamespace(
        config=SimpleNamespace(poll_interval=1, job_timeout=JOB_TIMEOUT, job_retention_days=7),
    )
    backend._client = fakeredis.FakeAsyncRedis(decode_responses=True)
    return backend


TICK_JOB_TIMEOUT = 20


def _tick_scheduler(backends, task, job_timeout=TICK_JOB_TIMEOUT):
    scheduler = MagicMock()
    scheduler.config = SimpleNamespace(
        mode=SCHEDULER_MODE_TICK, job_timeout=job_timeout, retry_backoff=60, concurrency=4,
        default_queue="default", queues=[], poll_interval=1, max_retries=3, max_jobs_per_tick=None,
    )
    scheduler._consumed_queues.return_value = ["default"]
    scheduler._backends = backends
    scheduler._cron_registry = {}
    scheduler._registry = {"t": task}
    scheduler._database_backend.return_value = None
    scheduler.run_as.return_value = None
    scheduler.run_hooks = AsyncMock(side_effect=lambda model, hook, payload, user: payload)
    return scheduler


def test_redis_supports_tick_mode():
    from kirak.scheduler.backends.redis import RedisBackend

    assert RedisBackend.SUPPORTS_TICK is True


async def test_next_run_at_is_none_for_an_empty_queue():
    backend = _redis_backend()

    assert await backend.next_run_at("default") is None
    await backend._client.aclose()


async def test_next_run_at_is_the_earliest_pending_run_at():
    backend = _redis_backend()
    now = int(time.time())
    await backend.enqueue("t", {}, run_at=now + 500)
    await backend.enqueue("t", {}, run_at=now + 120)

    assert await backend.next_run_at("default") == now + 120
    await backend._client.aclose()


async def test_next_run_at_includes_the_stale_time_of_a_running_job():
    backend = _redis_backend()
    now = int(time.time())
    await backend.enqueue("t", {}, run_at=now)
    job = await backend.dequeue("default")

    stale_at = int(await backend._client.hget(f"kirak:job:{job.id}", "started_at")) + backend._stale_after()
    assert await backend.next_run_at("default") == stale_at
    await backend._client.aclose()


async def test_a_killed_job_with_no_attempts_left_fails_instead_of_retrying():
    backend = _redis_backend()
    now = int(time.time())
    job_id = await backend.enqueue("t", {}, run_at=now, max_attempts=1)
    await backend.dequeue("default")
    # The worker died: its start is older than the stale cutoff
    await backend._client.hset(f"kirak:job:{job_id}", "started_at", str(now - JOB_TIMEOUT - STALE_GRACE_SECONDS - 5))

    assert await backend.reset_stale("default") == 1

    data = await backend._client.hgetall(f"kirak:job:{job_id}")
    assert data["status"] == "failed"
    assert data["error"] == "lease_expired"
    assert await backend.dequeue("default") is None
    await backend._client.aclose()


async def test_a_killed_job_with_attempts_left_is_requeued():
    backend = _redis_backend()
    now = int(time.time())
    job_id = await backend.enqueue("t", {}, run_at=now, max_attempts=3)
    await backend.dequeue("default")
    await backend._client.hset(f"kirak:job:{job_id}", "started_at", str(now - JOB_TIMEOUT - STALE_GRACE_SECONDS - 5))

    assert await backend.reset_stale("default") == 1

    assert (await backend._client.hget(f"kirak:job:{job_id}", "status")) == "pending"
    await backend._client.aclose()


async def test_a_redis_only_tick_runs_a_due_job_and_reports_the_next_due():
    backend = _redis_backend()
    task = AsyncMock()
    worker = Worker(_tick_scheduler({"redis": backend}, task))
    await worker.start()
    now = int(time.time())
    await backend.enqueue("t", sign_job_payload("t", {}), run_at=now)
    await backend.enqueue("t", sign_job_payload("t", {}), run_at=now + 3000)

    next_due = await worker.run_once(25.0)

    task.assert_awaited_once()
    assert next_due == now + 3000
    await backend._client.aclose()


async def test_a_tick_drains_jobs_on_both_providers_after_a_default_switch():
    # A job queued on the old default still runs while that provider stays configured
    redis = _redis_backend()
    task = AsyncMock()
    worker = Worker(_tick_scheduler({"redis": redis, "old-db": _FakeDbBackend()}, task))
    await worker.start()
    await redis.enqueue("t", sign_job_payload("t", {}), run_at=int(time.time()))

    await worker.run_once(25.0)

    task.assert_awaited_once()
    await redis._client.aclose()


class _FakeDbBackend:
    """Stands in for a database backend: nothing pending, no time limit of its own."""

    SUPPORTS_TICK = True

    def job_time_limit(self, job_timeout):
        return job_timeout

    async def reset_stale(self, queue):
        return 0

    async def dequeue(self, queue):
        return None

    async def next_run_at(self, queue):
        return None

    async def try_acquire_cron_lock(self, name, *, slot):
        return False


async def test_a_loops_only_provider_is_refused_before_any_provider_connects(monkeypatch):
    from kirak.core.exceptions import ConfigurationError
    from kirak.core.manifest import SCHEDULER_MODE_TICK
    from kirak.scheduler.scheduler import SchedulerModule

    redis_connect = AsyncMock()
    loops_only_connect = AsyncMock()
    providers = {
        "redis": SimpleNamespace(SUPPORTS_TICK=True, connect=redis_connect),
        "rabbit": SimpleNamespace(SUPPORTS_TICK=False, connect=loops_only_connect),
    }
    module = SchedulerModule()
    module._config = MagicMock(mode=SCHEDULER_MODE_TICK, job_timeout=20, min_interval_seconds=900)
    module._cron_registry = {}
    module._providers = MagicMock(names=list(providers))
    module._providers.get.side_effect = lambda name: providers[name]
    monkeypatch.setattr("kirak.scheduler.api_call.register", lambda scheduler: None)

    with pytest.raises(ConfigurationError, match="supports loops mode only"):
        await module.start()

    redis_connect.assert_not_awaited()
    loops_only_connect.assert_not_awaited()

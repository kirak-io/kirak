"""Finished jobs are removed after scheduler.job_retention_days (default 7). The
database backend's rows by a daily cron, Redis job hashes by an expiry; pending, running
and retrying jobs and schedule definitions are never removed."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from kirak.core.manifest import SchedulerManifest
from kirak.core.providers import ProviderSet
from kirak.scheduler.scheduler import HISTORY_CLEANUP_CRON, HISTORY_CLEANUP_TASK, SchedulerModule

DAY = 24 * 60 * 60


def test_default_is_seven_days():
    assert SchedulerManifest().job_retention_days == 7


def _scheduler(retention_days=7, provider_type="database", destroy_result=None):
    kirak = SimpleNamespace(
        manifest=SimpleNamespace(scheduler=SchedulerManifest(job_retention_days=retention_days)),
        destroy=AsyncMock(return_value=destroy_result or {"data": {"deleted_count": 2}}),
    )
    s = SchedulerModule(db_pool=None, kirak_instance=kirak)
    s._providers = ProviderSet(s._backend_registry, "main", {"main": {"type": provider_type}})
    return s, kirak


class TestCleanupRegistration:
    def test_registered_with_a_database_provider(self):
        s, _ = _scheduler()
        s._register_history_cleanup()
        assert s._cron_registry[HISTORY_CLEANUP_TASK][0] == HISTORY_CLEANUP_CRON

    def test_not_registered_when_history_is_kept_forever(self):
        s, _ = _scheduler(retention_days=0)
        s._register_history_cleanup()
        assert HISTORY_CLEANUP_TASK not in s._cron_registry

    def test_not_registered_without_a_database_provider(self):
        s, _ = _scheduler(provider_type="redis")
        s._register_history_cleanup()
        assert HISTORY_CLEANUP_TASK not in s._cron_registry


class TestPruneJobHistory:
    async def test_deletes_only_old_finished_job_rows(self):
        s, kirak = _scheduler(retention_days=7)
        before = datetime.now(timezone.utc) - timedelta(days=7)
        await s._prune_job_history({})
        after = datetime.now(timezone.utc) - timedelta(days=7)

        model, filters = kirak.destroy.await_args.args
        assert model == "scheduler_jobs"
        assert filters["status__in"] == ["done", "failed"]
        assert filters["cron_expression__is_null"] == 1  # schedule definitions are kept
        assert before <= datetime.fromisoformat(filters["completed_at__lt"]) <= after
        assert set(filters) == {"status__in", "completed_at__lt", "cron_expression__is_null"}

    async def test_nothing_to_delete_is_fine(self):
        s, _ = _scheduler(destroy_result={"data": {}})
        await s._prune_job_history({})


def _redis_backend(retention_days):
    fakeredis = pytest.importorskip("fakeredis")
    pytest.importorskip("lupa")
    from kirak.scheduler.backends.redis import RedisBackend

    backend = object.__new__(RedisBackend)
    backend.config = {"name": "redis"}
    backend.scheduler = SimpleNamespace(config=SimpleNamespace(
        poll_interval=1, job_timeout=60, job_retention_days=retention_days))
    backend._client = fakeredis.FakeAsyncRedis(decode_responses=True)
    return backend


async def _queued_job(backend):
    job_id = await backend.enqueue("t", {}, run_at=0)
    return job_id, f"kirak:job:{job_id}"


class TestRedisJobExpiry:
    async def test_a_done_job_expires_after_the_retention(self):
        backend = _redis_backend(7)
        job_id, key = await _queued_job(backend)
        await backend.ack(job_id)
        assert 7 * DAY - 5 <= await backend._client.ttl(key) <= 7 * DAY

    async def test_a_finally_failed_job_expires(self):
        backend = _redis_backend(2)
        job_id, key = await _queued_job(backend)
        await backend.nack(job_id, "boom", None)
        assert 2 * DAY - 5 <= await backend._client.ttl(key) <= 2 * DAY

    async def test_a_job_waiting_to_retry_does_not_expire(self):
        backend = _redis_backend(7)
        job_id, key = await _queued_job(backend)
        await backend.nack(job_id, "boom", 10**10)
        assert await backend._client.ttl(key) == -1

    async def test_a_pending_job_does_not_expire(self):
        backend = _redis_backend(7)
        _, key = await _queued_job(backend)
        assert await backend._client.ttl(key) == -1

    async def test_zero_keeps_finished_jobs_forever(self):
        backend = _redis_backend(0)
        job_id, key = await _queued_job(backend)
        await backend.ack(job_id)
        assert await backend._client.ttl(key) == -1

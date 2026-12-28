# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Crash recovery must not reset jobs another app instance is still running.

reset_stale used to put every 'running' job in the queue back to pending when any
instance started, so a restart could run a live job a second time. Now only jobs
running longer than job_timeout plus a grace period are reset, at startup and by a
periodic check, and the worker stops any job that runs longer than job_timeout.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from kirak.scheduler.backends.base import STALE_GRACE_SECONDS, Job
from kirak.scheduler.backends.database import DatabaseBackend
from kirak.scheduler.worker import Worker
from kirak.scheduler.scheduler import sign_job_payload, verified_job_payload

JOB_TIMEOUT = 600
STALE_AFTER = JOB_TIMEOUT + STALE_GRACE_SECONDS


# ---------------------------------------------------------------- database backend (SQL text only)
def _db_backend(dialect_name):
    dialect = MagicMock()
    dialect.name = dialect_name
    dialect.placeholder.side_effect = lambda i: "%s" if dialect_name == "mysql" else f"${i + 1}"
    dialect.epoch_now.return_value = "UNIX_TIMESTAMP()" if dialect_name == "mysql" else "FLOOR(EXTRACT(EPOCH FROM NOW()))::BIGINT"
    cursor = AsyncMock()
    cursor.rowcount = 2
    cursor.__aenter__ = AsyncMock(return_value=cursor)
    cursor.__aexit__ = AsyncMock(return_value=None)
    conn = AsyncMock()
    conn.cursor = MagicMock(return_value=cursor)
    conn.__aenter__ = AsyncMock(return_value=conn)
    conn.__aexit__ = AsyncMock(return_value=None)
    pool = MagicMock()
    pool.dialect = dialect
    pool.acquire = MagicMock(return_value=conn)
    scheduler = SimpleNamespace(db=pool, config=SimpleNamespace(poll_interval=1, job_timeout=JOB_TIMEOUT))
    backend = DatabaseBackend({}, scheduler)
    backend._dialect = dialect
    return backend, cursor


class TestDatabaseResetOnlyResetsExpiredLeases:
    async def test_mysql_resets_only_jobs_whose_lease_expired(self):
        backend, cursor = _db_backend("mysql")
        assert await backend.reset_stale("default") == 2  # one statement; the mock's rowcount
        reset_sql = cursor.execute.call_args_list[0][0][0]
        assert "lease_until < UNIX_TIMESTAMP()" in reset_sql
        assert "started_at < " not in reset_sql

    async def test_postgres_resets_only_jobs_whose_lease_expired(self):
        backend, cursor = _db_backend("postgres")
        await backend.reset_stale("default")
        reset_sql = cursor.execute.call_args_list[0][0][0]
        assert "lease_until < FLOOR(EXTRACT(EPOCH FROM NOW()))::BIGINT" in reset_sql

    async def test_a_job_with_no_attempts_left_fails_instead_of_resetting(self):
        backend, cursor = _db_backend("mysql")
        await backend.reset_stale("default")
        assert cursor.execute.await_count == 1
        sql, params = cursor.execute.call_args_list[0][0]
        assert "THEN 'failed'" in sql
        assert "attempts >= max_attempts" in sql
        assert params == ("lease_expired", "default")


# ---------------------------------------------------------------- redis backend (fakeredis with Lua)
class TestRedisResetOnlyResetsOldJobs:
    @pytest.fixture
    async def backend(self):
        pytest.importorskip("redis")
        fakeredis = pytest.importorskip("fakeredis")
        pytest.importorskip("lupa")
        from kirak.scheduler.backends.redis import RedisBackend

        scheduler = SimpleNamespace(config=SimpleNamespace(poll_interval=1, job_timeout=JOB_TIMEOUT, job_retention_days=7))
        backend = RedisBackend({}, scheduler)
        backend._client = fakeredis.FakeAsyncRedis(decode_responses=True)
        yield backend
        await backend._client.aclose()

    async def _running(self, backend, queue="default"):
        await backend.enqueue("t", {}, queue=queue, run_at=0)
        job = await backend.dequeue(queue)
        assert job is not None
        return job

    def _at(self, seconds_from_now):
        return patch("kirak.scheduler.backends.redis.time.time", return_value=__import__("time").time() + seconds_from_now)

    async def test_a_job_another_instance_is_running_is_left_alone(self, backend):
        job = await self._running(backend)
        assert await backend.reset_stale("default") == 0
        assert await backend._client.sismember("kirak:running:default", job.id)

    async def test_a_job_just_inside_the_cutoff_is_left_alone(self, backend):
        job = await self._running(backend)
        with self._at(STALE_AFTER - 5):
            assert await backend.reset_stale("default") == 0
        assert await backend._client.sismember("kirak:running:default", job.id)

    async def test_an_orphaned_job_is_reset_and_can_be_claimed_again(self, backend):
        job = await self._running(backend)
        with self._at(STALE_AFTER + 5):
            assert await backend.reset_stale("default") == 1
            assert not await backend._client.sismember("kirak:running:default", job.id)
            assert await backend._client.hget(f"kirak:job:{job.id}", "status") == "pending"
            again = await backend.dequeue("default")
        assert again.id == job.id and again.attempts == 2

    async def test_a_job_that_finished_is_not_queued_again(self, backend):
        job = await self._running(backend)
        await backend.ack(job.id)
        with self._at(STALE_AFTER + 5):
            assert await backend.reset_stale("default") == 0
        assert await backend.dequeue("default") is None

    async def test_a_job_without_a_start_time_counts_as_orphaned(self, backend):
        job = await self._running(backend)
        await backend._client.hdel(f"kirak:job:{job.id}", "started_at")
        assert await backend.reset_stale("default") == 1

    async def test_only_the_named_queue_is_touched(self, backend):
        emails = await self._running(backend, "emails")
        with self._at(STALE_AFTER + 5):
            assert await backend.reset_stale("default") == 0
        assert await backend._client.sismember("kirak:running:emails", emails.id)


# ---------------------------------------------------------------- worker
def _worker(job_timeout, backend, retry_backoff=60):
    scheduler = MagicMock()
    scheduler.config = SimpleNamespace(
        mode="loops", job_timeout=job_timeout, retry_backoff=retry_backoff, poll_interval=1, concurrency=2, default_queue="default",
    )
    scheduler._registry = {}
    scheduler._cron_registry = {}
    scheduler._consumed_queues.return_value = ["default"]
    scheduler._backends = {"q": backend}
    scheduler.run_hooks = AsyncMock(side_effect=lambda model, hook, payload, user: payload)
    worker = Worker(scheduler)
    worker._semaphores["q"] = asyncio.Semaphore(2)
    return worker, scheduler


def _backend(push=False):
    backend = AsyncMock()
    backend.is_push_based = push
    backend.reset_stale = AsyncMock(return_value=0)
    backend.dequeue = AsyncMock(return_value=None)
    backend.start_consuming = AsyncMock()
    backend.job_time_limit = MagicMock(side_effect=lambda job_timeout: job_timeout)
    return backend


class TestWorkerStopsLongJobs:
    async def test_a_job_over_the_timeout_is_stopped_and_retried(self):
        backend = _backend()
        worker, scheduler = _worker(0.05, backend)

        async def slow(payload):
            await asyncio.sleep(5)

        scheduler._registry["slow"] = slow
        await worker._run_job("q", backend, Job(1, "default", "slow", sign_job_payload("slow", {}), 1, 3))
        backend.ack.assert_not_called()
        job_id, error, retry_at = backend.nack.call_args[0]
        assert job_id == 1 and retry_at is not None
        assert "exceeded job_timeout (0.05s)" in error

    async def test_a_job_within_the_timeout_is_acked(self):
        backend = _backend()
        worker, scheduler = _worker(5, backend)
        scheduler._registry["quick"] = AsyncMock()
        await worker._run_job("q", backend, Job(1, "default", "quick", sign_job_payload("quick", {}), 1, 3))
        backend.ack.assert_awaited_once_with(1)

    async def test_the_last_attempt_over_the_timeout_fails_permanently(self):
        backend = _backend()
        worker, scheduler = _worker(0.05, backend)

        async def slow(payload):
            await asyncio.sleep(5)

        scheduler._registry["slow"] = slow
        await worker._run_job("q", backend, Job(1, "default", "slow", sign_job_payload("slow", {}), 3, 3))
        assert backend.nack.call_args[0][2] is None


class TestPeriodicStaleCheck:
    async def test_polled_backend_is_checked_at_start_and_then_periodically(self):
        backend = _backend()
        worker, _ = _worker(JOB_TIMEOUT, backend)
        with patch("kirak.scheduler.worker.STALE_CHECK_INTERVAL", 0.01):
            await worker.start()
            try:
                await asyncio.sleep(0.15)
            finally:
                await worker.stop()
        assert backend.reset_stale.await_count >= 3
        assert all(c.args == ("default",) for c in backend.reset_stale.await_args_list)

    async def test_every_consumed_queue_is_checked(self):
        backend = _backend()
        worker, scheduler = _worker(JOB_TIMEOUT, backend)
        scheduler._consumed_queues.return_value = ["default", "emails"]
        with patch("kirak.scheduler.worker.STALE_CHECK_INTERVAL", 0.01):
            await worker.start()
            try:
                await asyncio.sleep(0.1)
            finally:
                await worker.stop()
        checked = {c.args[0] for c in backend.reset_stale.await_args_list}
        assert checked == {"default", "emails"}

    async def test_push_backend_has_no_periodic_check(self):
        backend = _backend(push=True)
        worker, _ = _worker(JOB_TIMEOUT, backend)
        await worker.start()
        try:
            assert not [t for t in worker._tasks if "stale-loop" in t.get_name()]
        finally:
            await worker.stop()

    async def test_a_failing_check_does_not_stop_the_loop(self):
        backend = _backend()
        backend.reset_stale = AsyncMock(side_effect=[0, RuntimeError("redis down"), 0, 0, 0, 0])
        worker, _ = _worker(JOB_TIMEOUT, backend)
        with patch("kirak.scheduler.worker.STALE_CHECK_INTERVAL", 0.01):
            await worker.start()
            try:
                await asyncio.sleep(0.1)
            finally:
                await worker.stop()
        assert backend.reset_stale.await_count >= 4

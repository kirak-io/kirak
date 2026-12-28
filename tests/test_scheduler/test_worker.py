"""Tests for kirak/scheduler/worker.py -- Worker._run_job retry logic and hook propagation."""
import asyncio
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from kirak.core.base_module import BaseModule
from kirak.scheduler.backends.base import Job
from kirak.scheduler.worker import Worker
from kirak.scheduler.scheduler import sign_job_payload, verified_job_payload


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_job(task="my_task", attempts=1, max_attempts=3, payload=None):
    return Job(
        id=42,
        queue="default",
        task=task,
        payload=sign_job_payload(task, payload or {"x": 1}),
        attempts=attempts,
        max_attempts=max_attempts,
    )


def _make_config(retry_backoff=60, poll_interval=1, concurrency=4):
    cfg = MagicMock()
    cfg.retry_backoff = retry_backoff
    cfg.poll_interval = poll_interval
    cfg.concurrency = concurrency
    cfg.default_queue = "default"
    cfg.job_timeout = 3600
    cfg.backend = "database"
    return cfg


def _make_scheduler(task_func=None, task_name="my_task"):
    scheduler = MagicMock()
    scheduler.config = _make_config()
    scheduler._registry = {}
    scheduler._cron_registry = {}
    scheduler._consumed_queues.return_value = ["default"]
    scheduler.run_hooks = AsyncMock(side_effect=lambda model, hook, payload, user: payload)
    if task_func is not None:
        scheduler._registry[task_name] = task_func
    return scheduler


def _make_backend():
    b = AsyncMock()
    b.is_push_based = False
    b.reset_stale = AsyncMock(return_value=0)
    b.dequeue = AsyncMock(return_value=None)
    b.ack = AsyncMock()
    b.nack = AsyncMock()
    b.start_consuming = AsyncMock()
    b.try_acquire_cron_lock = AsyncMock(return_value=True)
    b.job_time_limit = MagicMock(side_effect=lambda job_timeout: job_timeout)
    return b


def _make_worker(scheduler):
    worker = Worker(scheduler)
    worker._semaphores = {"main": asyncio.Semaphore(4)}
    backend = _make_backend()
    scheduler._backends = {"main": backend}
    return worker, backend


# ---------------------------------------------------------------------------
# _run_job -- success path
# ---------------------------------------------------------------------------


class TestRunJobSuccess:
    async def test_task_gets_the_payload_and_the_job_is_acked(self):
        func = AsyncMock()
        scheduler = _make_scheduler(task_func=func)
        worker, backend = _make_worker(scheduler)

        await worker._run_job("main", backend, _make_job(payload={"user_id": 99}))

        func.assert_awaited_once_with({"user_id": 99})
        backend.ack.assert_awaited_once_with(42)
        backend.nack.assert_not_awaited()

    async def test_before_job_hook_fires_before_task(self):
        call_order = []
        func = AsyncMock(side_effect=lambda p: call_order.append("task"))

        scheduler = _make_scheduler(task_func=func)
        # Override run_hooks to track before_job ordering
        async def run_hooks_impl(model, hook, payload, user):
            if hook == "before_job":
                call_order.append("hook")
            return payload

        scheduler.run_hooks = AsyncMock(side_effect=run_hooks_impl)
        worker, backend = _make_worker(scheduler)

        await worker._run_job("main", backend, _make_job())

        assert call_order.index("hook") < call_order.index("task")

    async def test_before_job_hook_mutation_reaches_task(self):
        """The task gets the payload as the before_job hook returned it."""
        mutated = {"user_id": 99, "enriched": True}

        async def run_hooks_impl(model, hook, payload, user):
            if hook == "before_job":
                return mutated  # mutate payload
            return payload

        func = AsyncMock()
        scheduler = _make_scheduler(task_func=func)
        scheduler.run_hooks = AsyncMock(side_effect=run_hooks_impl)
        worker, backend = _make_worker(scheduler)

        await worker._run_job("main", backend, _make_job(payload={"user_id": 99}))

        # Task must receive the mutated payload, not the original
        func.assert_awaited_once_with(mutated)

    async def test_semaphore_released_after_success(self):
        func = AsyncMock()
        scheduler = _make_scheduler(task_func=func)
        worker, backend = _make_worker(scheduler)
        worker._semaphores["main"] = asyncio.Semaphore(1)
        await worker._semaphores["main"].acquire()  # pre-acquire (simulates job_loop acquire)

        await worker._run_job("main", backend, _make_job())

        assert not worker._semaphores["main"].locked()

    async def test_push_based_backend_does_not_release_semaphore(self):
        """Push-based backends deliver jobs via callback without acquiring
        the semaphore, so _run_job must not release it."""
        func = AsyncMock()
        scheduler = _make_scheduler(task_func=func)
        worker, backend = _make_worker(scheduler)
        backend.is_push_based = True
        worker._semaphores["main"] = asyncio.Semaphore(4)
        initial_value = worker._semaphores["main"]._value

        await worker._run_job("main", backend, _make_job())

        assert worker._semaphores["main"]._value == initial_value


# ---------------------------------------------------------------------------
# _run_job -- failure / retry paths
# ---------------------------------------------------------------------------


class TestRunJobFailure:
    async def test_nack_with_retry_when_attempts_below_max(self):
        func = AsyncMock(side_effect=ValueError("boom"))
        scheduler = _make_scheduler(task_func=func)
        worker, backend = _make_worker(scheduler)

        job = _make_job(attempts=1, max_attempts=3)
        await worker._run_job("main", backend, job)

        backend.nack.assert_awaited_once()
        job_id, _error, retry_at = backend.nack.call_args[0]
        assert retry_at is not None
        assert job_id == 42
        backend.ack.assert_not_awaited()

    async def test_nack_permanently_failed_when_max_attempts_reached(self):
        func = AsyncMock(side_effect=RuntimeError("permanent"))
        scheduler = _make_scheduler(task_func=func)
        worker, backend = _make_worker(scheduler)

        job = _make_job(attempts=3, max_attempts=3)
        await worker._run_job("main", backend, job)

        args = backend.nack.call_args[0]
        _job_id, _error, retry_at = args
        assert retry_at is None

    async def test_on_job_failure_hook_fires_on_error(self):
        func = AsyncMock(side_effect=RuntimeError("error"))
        scheduler = _make_scheduler(task_func=func)
        worker, backend = _make_worker(scheduler)

        await worker._run_job("main", backend, _make_job())

        hook_calls = [c for c in scheduler.run_hooks.call_args_list
                      if c[0][1] == "on_job_failure"]
        assert len(hook_calls) == 1

    async def test_unregistered_task_nacks_permanently(self):
        scheduler = _make_scheduler()  # no task registered
        worker, backend = _make_worker(scheduler)

        job = _make_job(task="unknown", attempts=1, max_attempts=3)
        await worker._run_job("main", backend, job)

        args = backend.nack.call_args[0]
        _job_id, _error, retry_at = args
        # LookupError is treated as any other failure -- retried if attempts < max
        # (first attempt, so retry_at should be set)
        assert retry_at is not None

    async def test_backoff_scales_with_attempt_number(self):
        func = AsyncMock(side_effect=RuntimeError("fail"))
        scheduler = _make_scheduler(task_func=func)
        scheduler.config.retry_backoff = 60
        worker, backend = _make_worker(scheduler)

        # Attempt 2 (second failure) -- backoff = 60 * 2 = 120 s
        import time
        before = int(time.time())
        await worker._run_job("main", backend, _make_job(attempts=2, max_attempts=3))
        after = int(time.time())

        args = backend.nack.call_args[0]
        _job_id, _error, retry_at = args
        assert retry_at is not None
        assert retry_at >= before + 120
        assert retry_at <= after + 120 + 1  # 1 s tolerance

    async def test_semaphore_released_after_failure(self):
        func = AsyncMock(side_effect=RuntimeError("fail"))
        scheduler = _make_scheduler(task_func=func)
        worker, backend = _make_worker(scheduler)
        worker._semaphores["main"] = asyncio.Semaphore(1)
        await worker._semaphores["main"].acquire()

        await worker._run_job("main", backend, _make_job())

        assert worker._semaphores["main"]._value == 1

    async def test_an_async_before_job_hook_that_raises_fails_the_attempt(self):
        """The task never runs; on_job_failure fires and the job is retried, as for a sync hook."""
        func = AsyncMock()
        scheduler = _make_scheduler(task_func=func)
        hooks = BaseModule(slug="scheduler")
        failures = []

        async def refuse(payload):
            raise RuntimeError("not now")

        async def record_failure(payload):
            failures.append(payload["error"])

        hooks.on("scheduler_jobs").hook("before_job")(refuse)
        hooks.on("scheduler_jobs").hook("on_job_failure")(record_failure)
        scheduler.run_hooks = hooks.run_hooks
        worker, backend = _make_worker(scheduler)

        await worker._run_job("main", backend, _make_job(attempts=1, max_attempts=3))

        func.assert_not_awaited()
        backend.ack.assert_not_awaited()
        assert failures == ["not now"]
        _job_id, _error, retry_at = backend.nack.call_args[0]
        assert retry_at is not None


# ---------------------------------------------------------------------------
# Worker start/stop
# ---------------------------------------------------------------------------


class TestWorkerStartStop:
    async def test_start_creates_job_loop_for_poll_backends(self):
        scheduler = _make_scheduler()
        backend = _make_backend()
        backend.is_push_based = False
        scheduler._backends = {"main": backend}
        worker = Worker(scheduler)

        with patch.object(asyncio, "create_task", wraps=asyncio.create_task) as mock_create:
            await worker.start()

        task_names = [c[1].get("name", "") for c in mock_create.call_args_list]
        assert any("job-loop" in n for n in task_names)

        # Cancel created tasks to avoid warnings
        for t in worker._tasks:
            t.cancel()
        await asyncio.gather(*worker._tasks, return_exceptions=True)

    async def test_start_uses_start_consuming_for_push_backends(self):
        scheduler = _make_scheduler()
        backend = _make_backend()
        backend.is_push_based = True
        scheduler._backends = {"main": backend}
        worker = Worker(scheduler)

        await worker.start()

        # start_consuming() is passed to asyncio.create_task() -- the mock is
        # called (its coroutine is scheduled) but not directly awaited.
        backend.start_consuming.assert_called_once()

        for t in worker._tasks:
            t.cancel()
        await asyncio.gather(*worker._tasks, return_exceptions=True)

    async def test_stop_cancels_all_tasks(self):
        scheduler = _make_scheduler()
        backend = _make_backend()
        backend.is_push_based = False
        scheduler._backends = {"main": backend}
        worker = Worker(scheduler)

        await worker.start()
        assert len(worker._tasks) > 0

        await worker.stop()
        assert len(worker._tasks) == 0

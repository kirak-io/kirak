"""Tests for kirak/scheduler/scheduler.py -- SchedulerModule public API."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from kirak.core.exceptions import KirakException
from kirak.core.providers import ProviderSet
from kirak.scheduler.backends.base import QueueBackend
from kirak.scheduler.scheduler import SchedulerModule
from kirak.scheduler.scheduler import sign_job_payload, verified_job_payload


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_scheduler(backend=None):
    """Return a SchedulerModule with an optional pre-injected backend."""
    s = SchedulerModule(db_pool=None)
    s._providers = ProviderSet(s._backend_registry, "main", {"main": {"type": "database"}})
    if backend is not None:
        s._backends = {"main": backend}
    return s


def _make_backend():
    b = AsyncMock()
    b.is_push_based = False
    b.enqueue = AsyncMock(return_value="job-123")
    b.connect = AsyncMock()
    b.disconnect = AsyncMock()
    return b


# ---------------------------------------------------------------------------
# task() decorator
# ---------------------------------------------------------------------------


class TestTaskDecorator:
    def test_registers_function_under_name(self):
        s = _make_scheduler()

        @s.task("my_task")
        async def handler(payload):
            pass

        assert "my_task" in s._registry
        assert s._registry["my_task"] is handler

    def test_returns_original_function(self):
        s = _make_scheduler()

        @s.task("echo")
        async def handler(payload):
            return payload

        assert handler.__name__ == "handler"

    def test_multiple_tasks_registered_independently(self):
        s = _make_scheduler()

        @s.task("a")
        async def a(payload): pass

        @s.task("b")
        async def b(payload): pass

        assert "a" in s._registry
        assert "b" in s._registry


# ---------------------------------------------------------------------------
# cron() decorator
# ---------------------------------------------------------------------------


class TestCronDecorator:
    def test_registers_in_cron_registry(self):
        s = _make_scheduler()

        @s.cron("*/5 * * * *")
        async def every_five(payload): pass

        assert "every_five" in s._cron_registry
        expr, func = s._cron_registry["every_five"]
        assert expr == "*/5 * * * *"

    def test_also_registers_in_task_registry(self):
        s = _make_scheduler()

        @s.cron("0 9 * * 1-5")
        async def digest(payload): pass

        assert "digest" in s._registry

    def test_explicit_name_overrides_function_name(self):
        s = _make_scheduler()

        @s.cron("0 0 1 * *", name="monthly")
        async def some_function(payload): pass

        assert "monthly" in s._cron_registry
        assert "some_function" not in s._cron_registry

    def test_invalid_expression_raises_at_registration_time(self):
        s = _make_scheduler()
        with pytest.raises(ValueError):
            @s.cron("not a cron")
            async def bad(payload): pass

    def test_expression_that_never_fires_raises_at_registration_time(self):
        s = _make_scheduler()
        with pytest.raises(ValueError, match="2 years"):
            @s.cron("0 0 31 2 *")
            async def never(payload): pass

    def test_queue_param_is_stored_in_cron_queues(self):
        s = _make_scheduler()
        # Patch _consumed_queues so the validation accepts "emails"
        s._consumed_queues = lambda: ["default", "emails"]

        @s.cron("0 9 * * 1-5", queue="emails")
        async def digest(payload): pass

        assert s._cron_queues["digest"] == "emails"

    def test_queue_none_stored_when_not_provided(self):
        s = _make_scheduler()

        @s.cron("0 9 * * 1-5")
        async def digest(payload): pass

        assert s._cron_queues.get("digest") is None

    def test_invalid_queue_raises_at_registration_time(self):
        s = _make_scheduler()
        s._consumed_queues = lambda: ["default"]

        with pytest.raises(ValueError, match="cron queue"):
            @s.cron("0 9 * * 1-5", queue="not-a-queue")
            async def digest(payload): pass


# ---------------------------------------------------------------------------
# enqueue()
# ---------------------------------------------------------------------------


class TestEnqueue:
    async def test_raises_not_started_error_when_not_started(self):
        s = _make_scheduler()  # no backend
        s.task("t")(lambda p: None)
        with pytest.raises(KirakException, match="not started") as ei:
            await s.enqueue({"task": "t", "payload": {}})
        assert ei.value.code == "SCHEDULER_NOT_STARTED"
        assert ei.value.status_code == 503

    async def test_raises_task_not_registered_for_unregistered_task(self):
        backend = _make_backend()
        s = _make_scheduler(backend=backend)
        with pytest.raises(KirakException, match="not registered") as ei:
            await s.enqueue({"task": "nonexistent", "payload": {}})
        assert ei.value.code == "TASK_NOT_REGISTERED"
        assert ei.value.status_code == 400

    async def test_returns_job_id_string(self):
        backend = _make_backend()
        s = _make_scheduler(backend=backend)
        s.task("t")(AsyncMock())
        result = await s.enqueue({"task": "t", "payload": {"x": 1}})
        assert result["status"] == "success"
        assert isinstance(result["data"]["job_id"], str)
        assert result["data"]["job_id"] == "job-123"

    async def test_passes_payload_to_backend(self):
        backend = _make_backend()
        s = _make_scheduler(backend=backend)
        s.task("t")(AsyncMock())
        await s.enqueue({"task": "t", "payload": {"key": "val"}})
        call_kwargs = backend.enqueue.call_args[1]
        assert verified_job_payload("t", call_kwargs["payload"]) == {"key": "val"}

    async def test_passes_queue_override_to_backend(self):
        backend = _make_backend()
        s = _make_scheduler(backend=backend)
        s.task("t")(AsyncMock())
        await s.enqueue({"task": "t", "payload": {}, "queue": "priority"})
        call_kwargs = backend.enqueue.call_args[1]
        assert call_kwargs["queue"] == "priority"

    async def test_deferred_run_at_forwarded_to_backend(self):
        backend = _make_backend()
        s = _make_scheduler(backend=backend)
        s.task("t")(AsyncMock())
        await s.enqueue({"task": "t", "payload": {}, "run_at": 9_999_999})
        call_kwargs = backend.enqueue.call_args[1]
        assert call_kwargs["run_at"] == 9_999_999

    async def test_skip_registry_check_allows_unregistered_task(self):
        backend = _make_backend()
        s = _make_scheduler(backend=backend)
        # Should not raise even though "ghost" is not registered
        result = await s.enqueue({"task": "ghost", "payload": {}, "_skip_registry_check": True})
        assert result["data"]["job_id"] == "job-123"

    async def test_sensitive_payload_raises_before_enqueue(self):
        backend = _make_backend()
        s = _make_scheduler(backend=backend)
        s.task("t")(AsyncMock())
        # The backend.enqueue() raises ValueError for sensitive keys
        backend.enqueue.side_effect = ValueError("sensitive key")
        with pytest.raises(KirakException, match="sensitive") as ei:
            await s.enqueue({"task": "t", "payload": {"password": "secret"}})
        assert ei.value.code == "INVALID_PAYLOAD"
        assert ei.value.status_code == 400


class TestEnqueueDictParams:
    async def test_dict_call_returns_envelope(self):
        backend = _make_backend()
        s = _make_scheduler(backend=backend)
        s._registry["send_welcome_email"] = AsyncMock()
        result = await s.enqueue({"task": "send_welcome_email", "payload": {"user_id": 1}})
        assert result["status"] == "success"
        assert result["data"]["job_id"] == "job-123"

    async def test_hook_payload_is_enveloped(self):
        backend = _make_backend()
        s = _make_scheduler(backend=backend)
        s._registry["send_welcome_email"] = AsyncMock()

        received = {}

        async def _capture(payload):
            received.update(payload)
            return payload

        s.hooks["scheduler_jobs"]["after_enqueue"] = [_capture]

        await s.enqueue({"task": "send_welcome_email", "payload": {"user_id": 1}})
        assert received["status"] == "success"
        assert received["data"]["job_id"] == "job-123"
        assert received["data"]["task"] == "send_welcome_email"

    async def test_before_enqueue_sees_priority_and_max_retries(self):
        backend = _make_backend()
        s = _make_scheduler(backend=backend)
        s.task("t")(AsyncMock())
        received = {}

        async def _capture(payload):
            received.update(payload["data"])

        s.hooks["scheduler_jobs"]["before_enqueue"] = [_capture]
        await s.enqueue({"task": "t", "priority": 7, "max_retries": 2})
        assert received["priority"] == 7
        assert received["max_retries"] == 2

    async def test_before_enqueue_changes_are_applied_to_the_job(self):
        backend = _make_backend()
        s = _make_scheduler(backend=backend)
        s.task("t")(AsyncMock())

        async def _rewrite(payload):
            payload["data"].update({
                "payload": {"x": 2}, "queue": "bulk", "run_at": 123,
                "priority": 5, "max_retries": 9,
            })
            return payload

        s.hooks["scheduler_jobs"]["before_enqueue"] = [_rewrite]
        result = await s.enqueue({"task": "t", "payload": {"x": 1}})
        kwargs = backend.enqueue.call_args.kwargs
        assert verified_job_payload("t", kwargs["payload"]) == {"x": 2}
        assert kwargs["queue"] == "bulk"
        assert kwargs["run_at"] == 123
        assert kwargs["priority"] == 5
        assert kwargs["max_attempts"] == 9
        assert result["data"]["queue"] == "bulk"

    async def test_before_enqueue_cannot_change_task_or_provider(self):
        backend = _make_backend()
        s = _make_scheduler(backend=backend)
        s.task("t")(AsyncMock())

        async def _rewrite(payload):
            payload["data"].update({"task": "other", "provider": "elsewhere"})
            return payload

        s.hooks["scheduler_jobs"]["before_enqueue"] = [_rewrite]
        result = await s.enqueue({"task": "t"})
        assert backend.enqueue.call_args.kwargs["task"] == "t"
        assert result["data"]["task"] == "t"
        assert result["data"]["provider"] == "main"

    async def test_before_enqueue_partial_data_keeps_other_values(self):
        backend = _make_backend()
        s = _make_scheduler(backend=backend)
        s.task("t")(AsyncMock())

        async def _only_queue(payload):
            return {"data": {"queue": "bulk"}}

        s.hooks["scheduler_jobs"]["before_enqueue"] = [_only_queue]
        await s.enqueue({"task": "t", "payload": {"x": 1}, "priority": 3})
        kwargs = backend.enqueue.call_args.kwargs
        assert kwargs["queue"] == "bulk"
        assert verified_job_payload("t", kwargs["payload"]) == {"x": 1}
        assert kwargs["priority"] == 3

    async def test_before_enqueue_returning_a_plain_dict_fails_before_queueing(self):
        backend = _make_backend()
        s = _make_scheduler(backend=backend)
        s.task("t")(AsyncMock())

        def _plain(payload):
            return {"queue": "bulk"}

        s.hooks["scheduler_jobs"]["before_enqueue"] = [_plain]
        with pytest.raises(TypeError, match="before_enqueue"):
            await s.enqueue({"task": "t"})
        backend.enqueue.assert_not_called()

    async def test_async_before_enqueue_that_raises_blocks_the_job(self):
        backend = _make_backend()
        s = _make_scheduler(backend=backend)
        s.task("t")(AsyncMock())

        async def _refuse(payload):
            raise ValueError("not allowed")

        s.hooks["scheduler_jobs"]["before_enqueue"] = [_refuse]
        with pytest.raises(ValueError, match="not allowed"):
            await s.enqueue({"task": "t"})
        backend.enqueue.assert_not_called()

    async def test_not_started_raises_scheduler_not_started(self):
        s = _make_scheduler()  # no backend
        with pytest.raises(KirakException) as ei:
            await s.enqueue({"task": "x"})
        assert ei.value.code == "SCHEDULER_NOT_STARTED"

    async def test_unregistered_task_raises_task_not_registered(self):
        backend = _make_backend()
        s = _make_scheduler(backend=backend)
        with pytest.raises(KirakException) as ei:
            await s.enqueue({"task": "not_registered"})
        assert ei.value.code == "TASK_NOT_REGISTERED"


# ---------------------------------------------------------------------------
# start() / stop()
# ---------------------------------------------------------------------------


class _FakeBackend(QueueBackend):
    """A backend that records its lifecycle and does nothing else."""

    TYPE_NAME = "fake"

    def __init__(self, config, scheduler=None):
        super().__init__(config, scheduler)
        self.connected = False
        self.disconnected = False

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.disconnected = True

    async def enqueue(self, task, payload, *, queue="default", priority=0, run_at, max_attempts=3):
        return "fake-1"

    async def dequeue(self, queue):
        return None

    async def ack(self, job_id):
        pass

    async def nack(self, job_id, error, retry_at):
        pass

    async def reset_stale(self, queue="default"):
        return 0

    async def start_consuming(self, queue, handler):
        pass


class TestLifecycle:
    def _fake_scheduler(self):
        s = SchedulerModule(db_pool=None)
        s.register_provider("fake", _FakeBackend)
        s._providers = ProviderSet(s._backend_registry, "main", {"main": {"type": "fake"}})
        return s

    async def test_start_connects_backend_and_starts_worker(self):
        s = self._fake_scheduler()
        mock_worker = MagicMock()
        mock_worker.start = AsyncMock()
        mock_worker.stop = AsyncMock()

        with patch("kirak.scheduler.worker.Worker", return_value=mock_worker):
            await s.start()

        assert s._backends["main"].connected is True
        mock_worker.start.assert_awaited_once()

    async def test_stop_stops_worker_and_disconnects_backend(self):
        s = SchedulerModule(db_pool=None)
        mock_backend = _make_backend()
        mock_worker = MagicMock()
        mock_worker.stop = AsyncMock()
        s._backends = {"main": mock_backend}
        s._worker = mock_worker

        await s.stop()

        mock_worker.stop.assert_awaited_once()
        mock_backend.disconnect.assert_awaited_once()
        assert s._backends == {}

    async def test_stop_is_safe_when_never_started(self):
        s = SchedulerModule(db_pool=None)
        # Should not raise even with no backend or worker
        await s.stop()

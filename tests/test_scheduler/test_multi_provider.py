# SPDX-License-Identifier: Apache-2.0
"""Several scheduler backends active at once: routing, lifecycle, workers, cron, schedules."""

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.core.manifest import SchedulerManifest
from kirak.core.providers import ProviderSet
from kirak.scheduler.backends.base import Job, QueueBackend
from kirak.scheduler.scheduler import SchedulerModule
from kirak.scheduler.worker import Worker
from kirak.scheduler.scheduler import sign_job_payload, sign_schedule, verified_job_payload


class _MemBackend(QueueBackend):
    """In-memory backend that records everything the scheduler does to it."""

    TYPE_NAME = "mem"

    def __init__(self, config, scheduler=None):
        super().__init__(config, scheduler)
        self.jobs = []
        self.enqueued = []
        self.acked = []
        self.nacked = []
        self.connected = False
        self.disconnected = False
        self.stale_reset = False
        self.lock_calls = []
        self.fail_connect = config.get("fail_connect", False)
        self.fail_enqueue = config.get("fail_enqueue", False)
        self.fail_dequeue = config.get("fail_dequeue", False)
        self.numeric_ids = config.get("numeric_ids", False)

    async def connect(self):
        if self.fail_connect:
            raise RuntimeError(f"{self.instance_name} is down")
        self.connected = True

    async def disconnect(self):
        self.disconnected = True

    async def enqueue(self, task, payload, *, queue="default", priority=0, run_at, max_attempts=3):
        if self.fail_enqueue:
            raise RuntimeError("broker unreachable")
        self._validate_payload(payload or {})
        number = len(self.enqueued) + 1
        job_id = str(number) if self.numeric_ids else f"{self.instance_name}-{number}"
        self.enqueued.append({"id": job_id, "task": task, "payload": payload, "queue": queue})
        self.jobs.append(Job(job_id, queue, task, payload or {}, 1, max_attempts))
        return job_id

    async def dequeue(self, queue):
        if self.fail_dequeue:
            raise RuntimeError("poll failed")
        return self.jobs.pop(0) if self.jobs else None

    async def ack(self, job_id):
        self.acked.append(job_id)

    async def nack(self, job_id, error, retry_at):
        self.nacked.append((job_id, retry_at))

    async def reset_stale(self, queue="default"):
        self.stale_reset = True
        return 0

    async def start_consuming(self, queue, handler):
        pass

    async def try_acquire_cron_lock(self, name, *, slot):
        self.lock_calls.append(name)
        return True


class _PushBackend(_MemBackend):
    TYPE_NAME = "push"

    @property
    def is_push_based(self):
        return True

    async def start_consuming(self, queue, handler):
        self.handler = handler


def _scheduler(providers, default, **manifest_fields):
    manifest = SchedulerManifest(
        default_provider=default, providers=providers, poll_interval=0.01, **manifest_fields
    )
    instance = SimpleNamespace(manifest=SimpleNamespace(scheduler=manifest))
    module = SchedulerModule(db_pool=None, kirak_instance=instance)
    module.register_provider("mem", _MemBackend)
    module.register_provider("push", _PushBackend)
    return module


TWO = {"a": {"type": "mem"}, "b": {"type": "mem"}}


async def _started(providers=None, default="a", **manifest_fields):
    module = _scheduler(providers or TWO, default, **manifest_fields)
    module.task("t")(AsyncMock())
    with patch("kirak.scheduler.worker.Worker.start", new=AsyncMock()):
        await module.start()
    return module


class TestEnqueueRouting:
    async def test_default_provider_gets_the_job(self):
        module = await _started()
        result = await module.enqueue({"task": "t", "payload": {}})
        assert result["data"]["provider"] == "a"
        assert len(module._backends["a"].enqueued) == 1
        assert module._backends["b"].enqueued == []

    async def test_provider_param_routes_to_another_backend(self):
        module = await _started()
        result = await module.enqueue({"task": "t", "payload": {}, "provider": "b"})
        assert result["data"]["provider"] == "b"
        assert result["data"]["job_id"] == "b-1"
        assert module._backends["a"].enqueued == []

    async def test_unlisted_provider_is_a_400(self):
        module = await _started()
        with pytest.raises(KirakException) as ei:
            await module.enqueue({"task": "t", "payload": {}, "provider": "redis"})
        assert ei.value.code == "PROVIDER_NOT_CONFIGURED"
        assert ei.value.status_code == 400
        assert ei.value.details["active"] == ["a", "b"]

    async def test_hooks_see_the_provider(self):
        module = await _started()
        seen = {}

        async def before(payload):
            seen["before"] = payload["data"]["provider"]
            return payload

        async def after(payload):
            seen["after"] = payload["data"]["provider"]
            return payload

        module.hooks["scheduler_jobs"] = {"before_enqueue": [before], "after_enqueue": [after]}
        await module.enqueue({"task": "t", "payload": {}, "provider": "b"})
        assert seen == {"before": "b", "after": "b"}

    async def test_backend_failure_is_queue_backend_error_and_does_not_touch_others(self):
        module = await _started({"a": {"type": "mem"}, "b": {"type": "mem", "fail_enqueue": True}})
        with pytest.raises(KirakException) as ei:
            await module.enqueue({"task": "t", "payload": {}, "provider": "b"})
        assert ei.value.code == "QUEUE_BACKEND_ERROR"
        assert ei.value.status_code == 503
        assert ei.value.details["provider"] == "b"
        result = await module.enqueue({"task": "t", "payload": {}, "provider": "a"})
        assert result["data"]["job_id"] == "a-1"

    async def test_sensitive_payload_is_invalid_payload_not_backend_error(self):
        module = await _started()
        with pytest.raises(KirakException) as ei:
            await module.enqueue({"task": "t", "payload": {"password": "x"}, "provider": "b"})
        assert ei.value.code == "INVALID_PAYLOAD"

    async def test_not_started_wins_over_provider_check(self):
        module = _scheduler(TWO, "a")
        with pytest.raises(KirakException) as ei:
            await module.enqueue({"task": "t", "provider": "nope"})
        assert ei.value.code == "SCHEDULER_NOT_STARTED"


class TestLifecycle:
    async def test_start_connects_every_backend(self):
        module = await _started()
        assert all(b.connected for b in module._backends.values())
        assert list(module._backends) == ["a", "b"]

    async def test_failed_connect_disconnects_the_ones_already_connected(self):
        module = _scheduler({"a": {"type": "mem"}, "b": {"type": "mem", "fail_connect": True}}, "a")
        first = module._providers.get("a")
        with pytest.raises(KirakException) as ei:
            await module.start()
        assert ei.value.code == "QUEUE_BACKEND_ERROR"
        assert ei.value.details["provider"] == "b"
        assert first.connected is True and first.disconnected is True
        assert module._backends == {}

    async def test_a_failed_start_leaves_the_scheduler_not_started(self):
        module = _scheduler({"a": {"type": "mem", "fail_connect": True}}, "a")
        with pytest.raises(KirakException):
            await module.start()
        with pytest.raises(KirakException) as ei:
            await module.enqueue({"task": "t"})
        assert ei.value.code == "SCHEDULER_NOT_STARTED"

    async def test_stop_disconnects_every_backend_even_if_one_fails(self):
        module = await _started()
        module._backends["a"].disconnect = AsyncMock(side_effect=RuntimeError("stuck"))
        await module.stop()
        assert module._backends == {}
        assert module._providers.get("b").disconnected is True

    async def test_missing_optional_package_gives_an_install_hint(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "redis.asyncio", None)
        module = _scheduler({"cache": {"type": "redis"}}, "cache")
        with pytest.raises(KirakException) as ei:
            await module.start()
        assert ei.value.code == "PROVIDER_IMPORT_ERROR"
        assert "pip install kirak[scheduler-redis]" in ei.value.message


class TestValidation:
    def _validate(self, module):
        module.provider_sets()[0].validate()

    def test_a_scheduler_needs_at_least_one_provider(self):
        with pytest.raises(ConfigurationError, match="No scheduler providers configured"):
            self._validate(_scheduler({}, None))

    def test_at_most_one_database_provider(self):
        module = _scheduler({"one": {"type": "database"}, "two": {"type": "database"}}, "one")
        with pytest.raises(ConfigurationError, match="at most one 'database'") as ei:
            self._validate(module)
        assert "one, two" in str(ei.value)

    def test_one_database_and_other_types_is_valid(self):
        module = _scheduler({"db": {"type": "database"}, "fast": {"type": "mem"}}, "fast")
        self._validate(module)

    def test_default_must_be_listed(self):
        with pytest.raises(ConfigurationError, match="not listed"):
            self._validate(_scheduler(TWO, "c"))

    def test_custom_type_registered_early_is_valid(self):
        module = _scheduler({"x": {"type": "custom"}}, "x")
        with pytest.raises(ConfigurationError, match="unknown type"):
            self._validate(module)
        module.register_provider("custom", _MemBackend)
        self._validate(module)

    def test_register_provider_rules(self):
        module = _scheduler(TWO, "a")
        with pytest.raises(TypeError, match="must subclass QueueBackend"):
            module.register_provider("bad", object)
        with pytest.raises(ValueError, match="already registered"):
            module.register_provider("redis", _MemBackend)

        @module.register_provider("decorated")
        class Decorated(_MemBackend):
            pass

        assert module._backend_registry.resolve("decorated") is Decorated


class TestSecrets:
    def test_urls_come_from_instance_scoped_env(self, monkeypatch):
        monkeypatch.setenv("KIRAK_SCHEDULER_CACHE_URL", "redis://cache:6379")
        monkeypatch.setenv("KIRAK_SCHEDULER_JOBS_URL", "redis://jobs:6379")
        pytest.importorskip("redis")
        module = _scheduler({"cache": {"type": "redis"}, "jobs": {"type": "redis"}}, "cache")
        assert module._providers.get("cache").config["url"] == "redis://cache:6379"
        assert module._providers.get("jobs").config["url"] == "redis://jobs:6379"

    def test_an_instance_named_after_its_type_reads_the_familiar_variable(self, monkeypatch):
        pytest.importorskip("redis")
        monkeypatch.setenv("KIRAK_SCHEDULER_REDIS_URL", "redis://legacy-name:6379")
        module = _scheduler({"redis": {"type": "redis"}}, "redis")
        assert module._providers.get("redis").config["url"] == "redis://legacy-name:6379"

    def test_url_in_kirak_json_is_rejected(self):
        pytest.importorskip("redis")
        module = _scheduler({"cache": {"type": "redis", "url": "redis://oops"}}, "cache")
        with pytest.raises(ConfigurationError, match="environment variables"):
            module._providers.get("cache")

    async def test_redis_connects_with_its_own_url_and_ssl_setting(self, monkeypatch):
        pytest.importorskip("redis")
        monkeypatch.setenv("KIRAK_SCHEDULER_CACHE_URL", "rediss://cache:6380")
        module = _scheduler({"cache": {"type": "redis", "redis_ssl": True}}, "cache")
        client = AsyncMock()
        with patch("redis.asyncio.from_url", new=AsyncMock(return_value=client)) as from_url:
            await module._providers.get("cache").connect()
        assert from_url.call_args.args[0] == "rediss://cache:6380"
        assert from_url.call_args.kwargs["ssl"] is True

    async def test_redis_falls_back_to_the_local_default_url(self, monkeypatch):
        pytest.importorskip("redis")
        monkeypatch.delenv("KIRAK_SCHEDULER_CACHE_URL", raising=False)
        module = _scheduler({"cache": {"type": "redis"}}, "cache")
        with patch("redis.asyncio.from_url", new=AsyncMock(return_value=AsyncMock())) as from_url:
            await module._providers.get("cache").connect()
        assert from_url.call_args.args[0] == "redis://localhost:6379"

    def test_rabbitmq_reads_its_url_and_prefetch_from_the_right_places(self, monkeypatch):
        pytest.importorskip("aio_pika")
        monkeypatch.setenv("KIRAK_SCHEDULER_RMQ_URL", "amqp://rmq/")
        module = _scheduler({"rmq": {"type": "rabbitmq"}}, "rmq", concurrency=7)
        backend = module._providers.get("rmq")
        assert backend.config["url"] == "amqp://rmq/"
        assert backend.scheduler.config.concurrency == 7


class TestWorkerRunsEveryBackend:
    async def test_jobs_on_both_backends_are_executed_and_acked_on_their_own_backend(self):
        module = _scheduler(TWO, "a")
        done = []

        async def handler(payload):
            done.append(payload["n"])

        module.task("t")(handler)
        await module.start()
        try:
            await module.enqueue({"task": "t", "payload": {"n": 1}})
            await module.enqueue({"task": "t", "payload": {"n": 2}, "provider": "b"})
            for _ in range(300):
                if len(done) == 2:
                    break
                await asyncio.sleep(0.01)
        finally:
            await module.stop()
        assert sorted(done) == [1, 2]
        assert module._providers.get("a").acked == ["a-1"]
        assert module._providers.get("b").acked == ["b-1"]

    async def test_every_backend_gets_stale_reset_and_its_own_concurrency_limit(self):
        module = _scheduler(TWO, "a", concurrency=3)
        module.task("t")(AsyncMock())
        await module.start()
        try:
            assert all(b.stale_reset for b in module._backends.values())
            assert set(module._worker._semaphores) == {"a", "b"}
            assert module._worker._semaphores["a"] is not module._worker._semaphores["b"]
            assert module._worker._semaphores["a"]._value == 3
        finally:
            await module.stop()

    async def test_a_failing_backend_does_not_stop_the_other_one(self):
        module = _scheduler({"a": {"type": "mem", "fail_dequeue": True}, "b": {"type": "mem"}}, "a")
        done = []

        async def handler(payload):
            done.append(payload["n"])

        module.task("t")(handler)
        await module.start()
        try:
            await module.enqueue({"task": "t", "payload": {"n": 5}, "provider": "b"})
            for _ in range(300):
                if done:
                    break
                await asyncio.sleep(0.01)
        finally:
            await module.stop()
        assert done == [5]

    async def test_push_backends_are_driven_by_a_handler_bound_to_their_name(self):
        module = _scheduler({"a": {"type": "mem"}, "p": {"type": "push"}}, "a")
        done = []

        async def handler(payload):
            done.append(payload)

        module.task("t")(handler)
        await module.start()
        try:
            for _ in range(100):
                if hasattr(module._providers.get("p"), "handler"):
                    break
                await asyncio.sleep(0.01)
            push = module._providers.get("p")
            await push.handler(Job("p-9", "default", "t", sign_job_payload("t", {"via": "push"}), 1, 3))
        finally:
            await module.stop()
        assert done == [{"via": "push"}]
        assert push.acked == ["p-9"]
        assert module._providers.get("a").acked == []

    async def test_failed_job_is_nacked_on_the_backend_that_delivered_it(self):
        module = _scheduler(TWO, "a")
        module._backends = {"a": module._providers.get("a"), "b": module._providers.get("b")}
        module.task("boom")(AsyncMock(side_effect=RuntimeError("nope")))
        worker = Worker(module)
        worker._semaphores = {"a": asyncio.Semaphore(1), "b": asyncio.Semaphore(1)}
        await worker._semaphores["b"].acquire()
        await worker._run_job("b", module._backends["b"], Job("b-1", "default", "boom", sign_job_payload("boom", {}), 3, 3))
        assert module._backends["b"].nacked == [("b-1", None)]
        assert module._backends["a"].nacked == []

    async def test_failure_hook_carries_the_provider(self):
        module = _scheduler(TWO, "a")
        module._backends = {"b": module._providers.get("b")}
        module.task("boom")(AsyncMock(side_effect=RuntimeError("nope")))
        seen = {}

        async def on_failure(payload):
            seen.update(payload)
            return payload

        module.hooks["scheduler_jobs"] = {"on_job_failure": [on_failure]}
        worker = Worker(module)
        worker._semaphores = {"b": asyncio.Semaphore(1)}
        await worker._semaphores["b"].acquire()
        await worker._run_job("b", module._backends["b"], Job("b-1", "default", "boom", sign_job_payload("boom", {}), 3, 3))
        assert seen["job"]["provider"] == "b"


class TestCronRouting:
    def _fired(self, module):
        return module._backends

    async def _one_cron_tick(self, module):
        worker = Worker(module)
        sleeps = AsyncMock(side_effect=[None, asyncio.CancelledError()])
        # A slot after the loop started, so the cron is due on the first tick.
        with patch("kirak.scheduler.worker.asyncio.sleep", new=sleeps), \
                patch("kirak.scheduler.cron.prev_run", return_value=10**10):
            await worker._cron_loop("default")

    async def _scheduler_with_backends(self):
        module = _scheduler(TWO, "a")
        module._backends = {"a": module._providers.get("a"), "b": module._providers.get("b")}
        return module

    async def test_cron_without_provider_fires_on_the_default(self):
        module = await self._scheduler_with_backends()

        @module.cron("* * * * *", name="tick")
        async def tick(payload):
            pass

        await self._one_cron_tick(module)
        assert [j["task"] for j in module._backends["a"].enqueued] == ["tick"]
        assert module._backends["b"].enqueued == []
        assert module._backends["a"].lock_calls == ["tick"]

    async def test_cron_with_provider_fires_and_locks_on_that_backend(self):
        module = await self._scheduler_with_backends()

        @module.cron("* * * * *", name="tick", provider="b")
        async def tick(payload):
            pass

        await self._one_cron_tick(module)
        assert [j["task"] for j in module._backends["b"].enqueued] == ["tick"]
        assert module._backends["a"].enqueued == []
        assert module._backends["b"].lock_calls == ["tick"]
        assert module._backends["a"].lock_calls == []

    def test_cron_provider_must_be_listed(self):
        module = _scheduler(TWO, "a")
        with pytest.raises(ValueError, match="not listed in kirak.json"):
            @module.cron("* * * * *", provider="nope")
            async def bad(payload):
                pass

    def test_cron_provider_is_recorded_per_task(self):
        module = _scheduler(TWO, "a")

        @module.cron("* * * * *", name="x", provider="b")
        async def x(payload):
            pass

        @module.cron("* * * * *", name="y")
        async def y(payload):
            pass

        assert module._cron_providers == {"x": "b", "y": None}


class TestDatabaseSchedulesArePinned:
    def _scheduler_with_default_elsewhere(self):
        module = _scheduler({"fast": {"type": "mem"}, "db": {"type": "database"}}, "fast")
        module._backends = {"fast": module._providers.get("fast"), "db": AsyncMock()}
        return module

    def test_database_backend_helper_finds_the_database_instance(self):
        module = self._scheduler_with_default_elsewhere()
        assert module._database_provider_name() == "db"
        assert module._database_backend() is module._backends["db"]

    def test_no_database_provider_means_no_database_backend(self):
        module = _scheduler(TWO, "a")
        module._backends = {"a": module._providers.get("a")}
        assert module._database_provider_name() is None
        assert module._database_backend() is None

    async def test_due_schedule_is_enqueued_on_the_database_provider_not_the_default(self):
        module = self._scheduler_with_default_elsewhere()
        module._backends["db"].try_acquire_cron_lock = AsyncMock(return_value=True)
        module.enqueue = AsyncMock(return_value={"data": {"job_id": "7"}})
        module._kirak_instance = SimpleNamespace(
            fetch=AsyncMock(return_value={"data": [{
                "id": 1, "cron_expression": "* * * * *", "last_run": 0,
                "payload": sign_schedule("* * * * *", None, {"path": "/x"}),
            }]}),
            update=AsyncMock(),
        )
        await Worker(module)._check_db_schedules("default", 10_000_000)
        assert module.enqueue.call_args.args[0]["provider"] == "db"
        module._backends["db"].try_acquire_cron_lock.assert_awaited_once_with("schedule:1", slot=ANY)

    async def test_schedules_do_nothing_without_a_database_provider(self):
        module = _scheduler(TWO, "a")
        module._backends = {"a": module._providers.get("a")}
        module._kirak_instance = SimpleNamespace(fetch=AsyncMock(), update=AsyncMock())
        await Worker(module)._check_db_schedules("default", 10_000_000)
        module._kirak_instance.fetch.assert_not_awaited()

    async def test_worker_starts_the_cron_loop_only_when_needed(self):
        module = _scheduler(TWO, "a")
        module.task("t")(AsyncMock())
        await module.start()
        try:
            names = {t.get_name() for t in module._worker._tasks}
            assert not any("cron" in n for n in names)
            assert names == {
                "kirak-scheduler-job-loop-a-default", "kirak-scheduler-job-loop-b-default",
                "kirak-scheduler-stale-loop-a", "kirak-scheduler-stale-loop-b",
            }
        finally:
            await module.stop()

    async def test_worker_starts_the_cron_loop_when_a_database_provider_is_running(self):
        module = _scheduler(TWO, "a")
        module._backends = {"a": module._providers.get("a")}
        worker = Worker(module)
        with patch.object(module, "_database_backend", return_value=object()):
            await worker.start()
        try:
            assert "kirak-scheduler-cron-loop" in {t.get_name() for t in worker._tasks}
        finally:
            await worker.stop()


class _Api:
    """A scheduler router wired to fake backends, with auth bypassed."""

    def __init__(self, providers, default):
        self.scheduler = _scheduler(providers, default)
        self.scheduler._backends = {n: self.scheduler._providers.get(n) for n in self.scheduler._providers.names}
        self.scheduler.task("t")(AsyncMock())
        self.scheduler._kirak_instance = SimpleNamespace(
            manifest=self.scheduler._kirak_instance.manifest,
            fetch=AsyncMock(), create=AsyncMock(), update=AsyncMock(), delete=AsyncMock(),
        )
        app = FastAPI()
        app.include_router(self.scheduler.router())
        self.client = TestClient(app)

    def call(self, method, path, **kwargs):
        dependency = AsyncMock(return_value={"role": "admin", "token": None, "status_code": 200})
        with patch("kirak.auth.operations.get_current_user.get_auth_dependency", return_value=dependency):
            return self.client.request(method, path, **kwargs)


class TestRouter:
    def test_enqueue_route_forwards_provider_and_returns_it(self):
        api = _Api(TWO, "a")
        response = api.call("POST", "/enqueue", json={"task": "t", "payload": {}, "provider": "b"})
        assert response.status_code == 200
        assert response.json()["data"]["provider"] == "b"
        assert response.json()["data"]["job_id"] == "b-1"

    def test_enqueue_route_uses_the_default_when_omitted(self):
        api = _Api(TWO, "a")
        assert api.call("POST", "/enqueue", json={"task": "t"}).json()["data"]["provider"] == "a"

    def test_registered_route_lists_providers(self):
        body = _Api(TWO, "a").call("GET", "/registered").json()
        assert body["status"] == "success"
        assert body["data"]["providers"] == ["a", "b"]
        assert body["data"]["default_provider"] == "a"

    def test_database_only_routes_are_400_without_a_database_provider(self):
        api = _Api(TWO, "a")
        for method, path in (("GET", "/jobs"), ("GET", "/jobs/1"), ("GET", "/schedules")):
            response = api.call(method, path)
            assert response.status_code == 400, path
            assert "'database'" in response.json()["detail"]

    def test_database_only_routes_work_with_a_database_provider_that_is_not_the_default(self):
        api = _Api({"fast": {"type": "mem"}, "db": {"type": "mem"}}, "fast")
        api.scheduler._providers._configs["db"]["type"] = "database"
        api.scheduler._kirak_instance.fetch.return_value = {"data": []}
        assert api.call("GET", "/jobs").status_code == 200

    def test_run_schedule_goes_to_the_database_provider_even_when_it_is_not_the_default(self):
        api = _Api({"fast": {"type": "mem"}, "db": {"type": "mem", "numeric_ids": True}}, "fast")
        api.scheduler._providers._configs["db"]["type"] = "database"
        api.scheduler._kirak_instance.fetch.return_value = {"data": [{
            "id": 3, "cron_expression": "0 9 * * 1", "status": "scheduled",
            "payload": sign_schedule("0 9 * * 1", None, {"path": "/x"}),
        }]}
        response = api.call("POST", "/schedules/3/run")
        assert response.status_code == 200
        assert api.scheduler._backends["db"].enqueued and not api.scheduler._backends["fast"].enqueued

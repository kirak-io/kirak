# SPDX-License-Identifier: Apache-2.0
"""Scheduler run_as (CALLER): a task runs as system, as the user who enqueued it (read again when
it runs), or as guest; only Kirak records who enqueued a job."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from kirak.core.context import get_user_context, user_context
from kirak.core.exceptions import KirakException
from kirak.core.providers import ProviderSet
from kirak.scheduler.backends.base import Job
from kirak.scheduler.scheduler import ENQUEUED_BY_KEY, SchedulerModule
from kirak.scheduler.worker import Worker
from kirak.scheduler.scheduler import sign_job_payload, verified_job_payload

ALICE = {"role": "user", "user_id": 7, "id": 7, "token": None}


def _scheduler():
    s = SchedulerModule(db_pool=None, auth=object())
    s._providers = ProviderSet(s._backend_registry, "main", {"main": {"type": "database"}})
    backend = AsyncMock()
    backend.is_push_based = False
    backend.enqueue = AsyncMock(return_value="job-1")
    backend.job_time_limit = lambda timeout: timeout
    s._backends = {"main": backend}
    return s, backend


def _stored_payload(backend):
    """What the backend was given, its signature checked and removed."""
    kwargs = backend.enqueue.await_args.kwargs
    return verified_job_payload(kwargs["task"], kwargs["payload"])


class TestRegistration:
    def test_values(self):
        s, _ = _scheduler()

        @s.task("a", run_as="system")
        async def a(payload):
            pass

        @s.task("b", run_as="caller")
        async def b(payload):
            pass

        @s.task("c")
        async def c(payload):
            pass

        assert (s.run_as("a"), s.run_as("b"), s.run_as("c")) == ("system", "caller", None)
        with pytest.raises(ValueError, match="run_as"):
            s.task("d", run_as="admin")

    def test_a_cron_cannot_run_as_its_caller(self):
        s, _ = _scheduler()
        with pytest.raises(ValueError, match="run_as"):
            s.cron("0 * * * *", run_as="caller")

        @s.cron("0 * * * *", run_as="system")
        async def nightly(payload):
            pass

        assert s.run_as("nightly") == "system"


class TestEnqueue:
    async def test_the_enqueuer_is_recorded_for_a_caller_task(self):
        s, backend = _scheduler()

        @s.task("report", run_as="caller")
        async def report(payload):
            pass

        with user_context(ALICE):
            result = await s.enqueue({"task": "report", "payload": {"month": 10}})
        assert _stored_payload(backend) == {"month": 10, ENQUEUED_BY_KEY: 7}
        assert result["data"]["payload"] == {"month": 10}  # never shown back

    async def test_a_sent_enqueuer_is_stripped(self):
        s, backend = _scheduler()

        @s.task("report", run_as="caller")
        async def report(payload):
            pass

        @s.task("plain")
        async def plain(payload):
            pass

        with user_context(ALICE):
            await s.enqueue({"task": "report", "payload": {ENQUEUED_BY_KEY: 1}})
        assert _stored_payload(backend)[ENQUEUED_BY_KEY] == 7
        await s.enqueue({"task": "plain", "payload": {ENQUEUED_BY_KEY: 1, "x": 1}})
        assert _stored_payload(backend) == {"x": 1}

    async def test_a_hook_cannot_set_the_enqueuer(self):
        s, backend = _scheduler()

        @s.task("plain")
        async def plain(payload):
            pass

        @s.hook("before_enqueue")
        async def forge(envelope):
            envelope["data"]["payload"] = {ENQUEUED_BY_KEY: 1}
            return envelope

        await s.enqueue({"task": "plain", "payload": {}})
        assert _stored_payload(backend) == {}

    @pytest.mark.parametrize("caller", [None, {"role": "system", "user_id": None, "token": None}])
    async def test_a_caller_task_needs_a_signed_in_user(self, caller):
        s, _ = _scheduler()

        @s.task("report", run_as="caller")
        async def report(payload):
            pass

        with user_context(caller):
            with pytest.raises(KirakException) as exc:
                await s.enqueue({"task": "report", "payload": {}})
        assert exc.value.code == "CALLER_REQUIRED"


class TestWorker:
    async def _run(self, s, task, payload, monkeypatch, user=None):
        seen = {}

        async def func(received):
            seen["payload"] = received
            seen["caller"] = get_user_context()

        s._registry[task] = func
        lookups = []

        async def caller_for_user(auth, user_id):
            lookups.append(user_id)
            if user is None:
                raise KirakException("Account is closed", code="ACCOUNT_CLOSED", status_code=403)
            return user

        monkeypatch.setattr("kirak.auth.operations.get_current_user.caller_for_user", caller_for_user)
        worker = Worker(s)
        worker._semaphores = {"main": asyncio.Semaphore(1)}
        backend = s._backends["main"]
        backend.ack = AsyncMock()
        backend.nack = AsyncMock()
        await worker._run_job("main", backend, Job(1, "default", task, sign_job_payload(task, payload), 1, 1))
        return seen, lookups, backend

    async def test_system(self, monkeypatch):
        s, _ = _scheduler()
        s._set_run_as("t", "system")
        seen, _, backend = await self._run(s, "t", {"a": 1}, monkeypatch)
        assert seen["caller"]["role"] == "system"
        backend.ack.assert_awaited_once()

    async def test_caller_is_read_again_and_the_key_never_reaches_the_task(self, monkeypatch):
        s, _ = _scheduler()
        s._set_run_as("t", "caller")
        seen, lookups, _ = await self._run(s, "t", {"a": 1, ENQUEUED_BY_KEY: 7}, monkeypatch, user=ALICE)
        assert lookups == [7]
        assert seen["caller"] == ALICE and seen["payload"] == {"a": 1}

    async def test_a_closed_account_fails_the_job(self, monkeypatch):
        s, _ = _scheduler()
        s._set_run_as("t", "caller")
        seen, _, backend = await self._run(s, "t", {ENQUEUED_BY_KEY: 7}, monkeypatch, user=None)
        assert seen == {}
        backend.nack.assert_awaited_once()
        assert "Account is closed" in backend.nack.await_args.args[1]

    async def test_without_run_as_the_task_runs_as_guest(self, monkeypatch):
        s, _ = _scheduler()
        seen, lookups, _ = await self._run(s, "t", {ENQUEUED_BY_KEY: 7, "a": 1}, monkeypatch)
        assert seen["caller"] is None and lookups == [] and seen["payload"] == {"a": 1}


class TestSignedJobs:
    """A job is run only when its signature matches; one written straight into Redis,
    RabbitMQ or the jobs table without the app's secret is refused, not retried."""

    async def _run_stored(self, s, task, stored):
        ran = []

        async def func(payload):
            ran.append((payload, get_user_context()))

        s._registry[task] = func
        worker = Worker(s)
        worker._semaphores = {"main": asyncio.Semaphore(1)}
        backend = s._backends["main"]
        backend.ack, backend.nack = AsyncMock(), AsyncMock()
        await worker._run_job("main", backend, Job(1, "default", task, stored, 1, 3))
        return ran, backend

    async def test_an_unsigned_job_is_refused_and_not_retried(self):
        s, _ = _scheduler()
        ran, backend = await self._run_stored(s, "t", {"a": 1})
        assert ran == []
        backend.ack.assert_not_awaited()
        job_id, error, retry_at = backend.nack.await_args.args
        assert "no valid signature" in error and retry_at is None

    async def test_a_changed_enqueuer_breaks_the_signature(self):
        s, _ = _scheduler()
        s._set_run_as("t", "caller")
        stored = sign_job_payload("t", {"a": 1, ENQUEUED_BY_KEY: 7})
        stored[ENQUEUED_BY_KEY] = 1   # someone with Redis access tries to run it as user 1
        ran, backend = await self._run_stored(s, "t", stored)
        assert ran == [] and "no valid signature" in backend.nack.await_args.args[1]

    async def test_a_signature_for_another_task_is_refused(self):
        s, _ = _scheduler()
        ran, _ = await self._run_stored(s, "t", sign_job_payload("other", {"a": 1}))
        assert ran == []

    async def test_another_apps_secret_is_refused(self, monkeypatch):
        s, _ = _scheduler()
        monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "another-app-" + "x" * 40)
        stored = sign_job_payload("t", {"a": 1})
        monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "this-app-" + "y" * 40)
        ran, _ = await self._run_stored(s, "t", stored)
        assert ran == []

    async def test_a_sent_signature_is_replaced(self):
        from kirak.scheduler.scheduler import JOB_SIGNATURE_KEY

        s, backend = _scheduler()

        @s.task("t")
        async def t(payload):
            pass

        await s.enqueue({"task": "t", "payload": {"a": 1, JOB_SIGNATURE_KEY: "forged"}})
        stored = backend.enqueue.await_args.kwargs["payload"]
        assert stored[JOB_SIGNATURE_KEY] != "forged"
        assert verified_job_payload("t", stored) == {"a": 1}

    async def test_a_signed_job_runs_with_the_payload_only(self):
        s, _ = _scheduler()
        ran, backend = await self._run_stored(s, "t", sign_job_payload("t", {"a": 1}))
        assert ran == [({"a": 1}, None)]
        backend.ack.assert_awaited_once()

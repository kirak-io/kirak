# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The worker consumes default_queue plus the queues listed in scheduler.queues.

The worker used to poll only default_queue, so a job enqueued with
"queue": "emails" stayed pending forever.
"""
import asyncio
import json
import logging
from types import SimpleNamespace

import pytest

from kirak.core.manifest import SchedulerManifest, load_manifest
from kirak.scheduler.backends.base import Job, QueueBackend
from kirak.scheduler.scheduler import SchedulerModule


class QueueAwareBackend(QueueBackend):
    """Keeps jobs per queue like the real backends, and records what the worker asks of it."""

    TYPE_NAME = "qmem"

    def __init__(self, config, scheduler=None):
        super().__init__(config, scheduler)
        self.jobs = []
        self.polled = []
        self.reset_queues = []
        self.consumed = []

    async def connect(self): ...
    async def disconnect(self): ...

    async def enqueue(self, task, payload, *, queue="default", priority=0, run_at, max_attempts=3):
        job_id = f"{queue}-{len(self.jobs) + 1}"
        self.jobs.append(Job(job_id, queue, task, payload or {}, 1, max_attempts))
        return job_id

    async def dequeue(self, queue):
        self.polled.append(queue)
        for i, job in enumerate(self.jobs):
            if job.queue == queue:
                return self.jobs.pop(i)
        return None

    async def ack(self, job_id): ...
    async def nack(self, job_id, error, retry_at): ...

    async def reset_stale(self, queue="default"):
        self.reset_queues.append(queue)
        return 0

    async def start_consuming(self, queue, handler):
        self.consumed.append(queue)

    async def try_acquire_cron_lock(self, name, *, slot):
        return True


class PushQueueBackend(QueueAwareBackend):
    TYPE_NAME = "pushq"

    @property
    def is_push_based(self):
        return True


def _module(backend_type="qmem", **manifest_fields):
    manifest = SchedulerManifest(
        default_provider="q", providers={"q": {"type": backend_type}}, poll_interval=0.01, **manifest_fields
    )
    module = SchedulerModule(db_pool=None, kirak_instance=SimpleNamespace(manifest=SimpleNamespace(scheduler=manifest)))
    module.register_provider("qmem", QueueAwareBackend)
    module.register_provider("pushq", PushQueueBackend)
    return module


async def _run(module, jobs, wait=0.3):
    """Start the module, enqueue (queue, label) jobs and return the labels that ran."""
    ran = []

    async def task(payload):
        ran.append(payload["label"])

    module.task("t")(task)
    await module.start()
    try:
        for queue, label in jobs:
            params = {"task": "t", "payload": {"label": label}}
            if queue:
                params["queue"] = queue
            await module.enqueue(params)
        await asyncio.sleep(wait)
    finally:
        await module.stop()
    return ran


def _capture_warnings(module):
    """Module loggers do not propagate, so caplog cannot see them; attach a handler."""
    messages = []

    class Collect(logging.Handler):
        def emit(self, record):
            if "is not consumed by this app" in record.getMessage():
                messages.append(record.getMessage())

    module.logger.addHandler(Collect())
    return messages


class TestListedQueuesAreConsumed:
    async def test_job_on_a_listed_queue_runs(self):
        module = _module(queues=["emails"])
        ran = await _run(module, [(None, "default"), ("emails", "email")])
        assert sorted(ran) == ["default", "email"]

    async def test_several_listed_queues_all_run(self):
        module = _module(queues=["emails", "sync"])
        ran = await _run(module, [("emails", "a"), ("sync", "b"), (None, "c")])
        assert sorted(ran) == ["a", "b", "c"]

    async def test_default_queue_is_consumed_even_when_not_listed(self):
        module = _module(default_queue="main", queues=["emails"])
        ran = await _run(module, [(None, "main-job"), ("emails", "email")])
        assert sorted(ran) == ["email", "main-job"]

    async def test_listing_the_default_queue_does_not_start_a_second_loop(self):
        module = _module(queues=["default", "emails"])
        await module.start()
        try:
            assert module._consumed_queues() == ["default", "emails"]
            assert len([t for t in module._worker._tasks if "job-loop" in t.get_name()]) == 2
        finally:
            await module.stop()


class TestUnlistedQueuesAreNotConsumed:
    async def test_job_on_an_unlisted_queue_stays_queued(self):
        module = _module(queues=["emails"])
        ran = await _run(module, [("reports", "report")])
        assert ran == []
        assert [j.id for j in module._providers.get("q").jobs] == ["reports-1"]

    async def test_enqueue_still_succeeds_and_warns_once_per_queue(self):
        module = _module(queues=["emails"])
        warnings = _capture_warnings(module)
        await _run(module, [("reports", "a"), ("reports", "b"), ("audit", "c")])
        assert len(warnings) == 2
        assert "'reports'" in warnings[0] and "consumed: default, emails" in warnings[0]
        assert "'audit'" in warnings[1]

    async def test_consumed_queues_do_not_warn(self):
        module = _module(queues=["emails"])
        warnings = _capture_warnings(module)
        await _run(module, [(None, "a"), ("emails", "b")])
        assert warnings == []


class TestPerQueueWork:
    async def test_every_queue_gets_its_own_stale_reset_and_poll_loop(self):
        module = _module(queues=["emails", "sync"])
        await module.start()
        try:
            await asyncio.sleep(0.1)
            backend = module._providers.get("q")
            assert backend.reset_queues == ["default", "emails", "sync"]
            assert set(backend.polled) == {"default", "emails", "sync"}
        finally:
            await module.stop()

    async def test_push_backend_consumes_each_queue(self):
        module = _module("pushq", queues=["emails", "sync"])
        await module.start()
        try:
            await asyncio.sleep(0.05)
            assert module._providers.get("q").consumed == ["default", "emails", "sync"]
        finally:
            await module.stop()

    async def test_concurrency_limit_is_shared_by_a_backends_queues(self):
        module = _module(queues=["emails", "sync"], concurrency=2)
        await module.start()
        try:
            assert set(module._worker._semaphores) == {"q"}
            assert module._worker._semaphores["q"]._value == 2
        finally:
            await module.stop()


class TestManifest:
    def _load(self, tmp_path, scheduler):
        (tmp_path / "kirak.json").write_text(json.dumps({"version": "1", "scheduler": scheduler}), encoding="utf-8")
        return load_manifest(tmp_path)

    def test_queues_defaults_to_empty(self):
        assert SchedulerManifest().queues == []

    def test_queues_are_read_from_kirak_json(self, tmp_path):
        assert self._load(tmp_path, {"queues": ["emails", "sync"]}).scheduler.queues == ["emails", "sync"]

    @pytest.mark.parametrize("bad", [[""], [1], ["a", "a"], ["x" * 101], "emails"])
    def test_invalid_queues_are_rejected(self, tmp_path, bad):
        with pytest.raises(ValueError, match="validation failed"):
            self._load(tmp_path, {"queues": bad})

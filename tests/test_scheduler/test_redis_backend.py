# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Unit tests for RedisBackend enqueue/dequeue behaviour."""
import time
from types import SimpleNamespace

import pytest


def _make_backend():
    fakeredis = pytest.importorskip("fakeredis")
    pytest.importorskip("lupa")
    from kirak.scheduler.backends.redis import RedisBackend

    backend = object.__new__(RedisBackend)
    backend.config = {"name": "redis"}
    backend._scheduler = SimpleNamespace(config=SimpleNamespace(poll_interval=1, job_timeout=60))
    backend._client = fakeredis.FakeAsyncRedis(decode_responses=True)
    return backend


class TestPriorityClamping:
    @pytest.mark.asyncio
    async def test_high_priority_deferred_job_not_dequeued_early(self):
        """priority=4_000_000 must not pull a job deferred 1 hour into the ready window."""
        backend = _make_backend()
        now = int(time.time())

        await backend.enqueue("task", {}, run_at=now + 3600, priority=4_000_000)
        job = await backend.dequeue("default")

        assert job is None, "deferred job was dequeued early due to unclamped priority"
        await backend._client.aclose()

    @pytest.mark.asyncio
    async def test_negative_priority_due_job_is_dequeued(self):
        """priority=-100_000 must not delay a job by more than 1 second.

        With the clamp the max negative offset is 0.999 s. Using run_at=now-1
        ensures the clamped score (now-1+0.999 = now-0.001) is still below now.
        """
        backend = _make_backend()
        now = int(time.time())

        await backend.enqueue("task", {}, run_at=now - 1, priority=-100_000)
        job = await backend.dequeue("default")

        assert job is not None, "due job was withheld due to unclamped negative priority"
        await backend._client.aclose()

    @pytest.mark.asyncio
    async def test_priority_orders_simultaneous_jobs(self):
        """Higher priority is dequeued first among jobs with the same run_at."""
        backend = _make_backend()
        now = int(time.time())

        await backend.enqueue("low", {}, run_at=now, priority=0)
        await backend.enqueue("high", {}, run_at=now, priority=500)

        first = await backend.dequeue("default")
        second = await backend.dequeue("default")

        assert first is not None and second is not None
        assert first.task == "high"
        assert second.task == "low"
        await backend._client.aclose()

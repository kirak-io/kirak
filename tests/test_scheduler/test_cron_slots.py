# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A cron firing is claimed per minute fired, not per cron name.

The database and Redis locks were keyed by cron name and held for 55 s from when they were
taken. Two replicas whose 60 s ticks were 55-60 s apart both fired the same minute (the
lock had expired when the second one ticked), and the replica that ticked last held the
lock over the next minute's first tick, so crons ran about 59 s after their minute.

The replicas here run the worker's real cron loop on a shared fake clock.
"""
import asyncio
import heapq
import itertools
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import kirak.scheduler.worker as worker_module
from kirak.scheduler.cron import CronExpression, prev_run
from kirak.scheduler.worker import Worker

REAL_SLEEP = asyncio.sleep
T0 = 1_790_000_000 - 1_790_000_000 % 60  # a minute boundary


class Clock:
    """Fake time for the cron loops: sleep() waits until the test moves the clock past it."""

    def __init__(self, now):
        self.now = now
        self._waiters = []
        self._order = itertools.count()

    async def sleep(self, seconds):
        future = asyncio.get_running_loop().create_future()
        heapq.heappush(self._waiters, (self.now + seconds, next(self._order), future))
        await future

    async def settle(self):
        for _ in range(50):
            await REAL_SLEEP(0)

    async def run_until(self, end):
        while self._waiters and self._waiters[0][0] <= end:
            wake, _, future = heapq.heappop(self._waiters)
            self.now = wake
            future.set_result(None)
            await self.settle()
        self.now = end


class SharedLocks:
    """The lock store the replicas share, on the fake clock: per (name, minute) claims, or
    the old per-name lock held for ttl_seconds (what the database and Redis did)."""

    def __init__(self, clock):
        self.clock = clock
        self.until = {}
        self.claimed = set()

    async def try_acquire_cron_lock(self, name, ttl_seconds=65, *, slot=None):
        if slot is not None:
            if (name, slot) in self.claimed:
                return False
            self.claimed.add((name, slot))
            return True
        if self.until.get(name, 0) > self.clock.now:
            return False
        self.until[name] = self.clock.now + ttl_seconds
        return True


def _replica(label, locks, fired, expr="* * * * *"):
    scheduler = MagicMock()
    scheduler.config = SimpleNamespace(default_queue="default")
    scheduler._cron_registry = {"tick": (expr, None)}
    scheduler._cron_providers = {}
    scheduler._cron_queues = {}
    scheduler._providers.default = "db"
    scheduler._get_backend = MagicMock(return_value=locks)
    scheduler._database_backend = MagicMock(return_value=None)

    async def enqueue(job):
        fired.append((label, locks.clock.now))

    scheduler.enqueue = enqueue
    return Worker(scheduler)


@pytest.fixture
def clock(monkeypatch):
    clock = Clock(T0 + 2)
    monkeypatch.setattr(worker_module, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(worker_module, "asyncio", SimpleNamespace(sleep=clock.sleep, CancelledError=asyncio.CancelledError))
    return clock


async def _run_two_replicas(clock, second_starts_after, minutes, expr="* * * * *"):
    """Replica A starts at T0+2, replica B second_starts_after seconds later."""
    locks, fired = SharedLocks(clock), []
    tasks = [asyncio.create_task(_replica("A", locks, fired, expr)._cron_loop("default"))]
    await clock.settle()
    await clock.run_until(T0 + 2 + second_starts_after)
    tasks.append(asyncio.create_task(_replica("B", locks, fired, expr)._cron_loop("default")))
    await clock.settle()
    await clock.run_until(T0 + minutes * 60)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    return fired


class TestTwoReplicas:
    @pytest.mark.parametrize("apart", [57, 30, 3])
    async def test_each_minute_fires_once_soon_after_it_starts(self, clock, apart):
        fired = await _run_two_replicas(clock, apart, minutes=8)
        minutes = sorted(at // 60 for _, at in fired)
        # Every minute fires exactly once, by replica A, which ticks first in each (2 s in).
        assert minutes == list(range(T0 // 60 + 1, T0 // 60 + 8)), fired
        assert all(at % 60 == 2 for _, at in fired), f"late firings: {fired}"

    async def test_an_hourly_cron_fires_once_per_hour(self, clock):
        fired = await _run_two_replicas(clock, 57, minutes=185, expr="0 * * * *")
        hours = [at // 3600 for _, at in fired]
        assert len(hours) == len(set(hours)) == 3, fired


class TestPrevRun:
    @pytest.mark.parametrize("expr", [
        "* * * * *", "*/15 * * * *", "0 * * * *", "30 9 * * 1-5", "0 0 1 * *", "0 0 * * 0", "5 4 29 2 *",
    ])
    def test_matches_a_minute_by_minute_scan_backwards(self, expr):
        cron = CronExpression(expr)
        from datetime import datetime, timezone

        for at in (T0, T0 + 59, T0 + 3601, T0 + 86_400 * 3 + 7):
            expected = at - at % 60
            while not cron.matches(datetime.fromtimestamp(expected, tz=timezone.utc)):
                expected -= 60
                if expected <= at - at % 60 - 2 * 366 * 86_400:
                    expected = None
                    break
            assert prev_run(expr, at) == expected, (expr, at)

    def test_none_when_nothing_matches_within_two_years(self):
        assert prev_run("0 0 30 2 *", T0) is None  # Feb 30 does not exist

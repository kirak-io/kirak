# SPDX-License-Identifier: Apache-2.0
"""scheduler.next_due_webhook_url in tick mode: the next-due notify after a write."""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kirak.core.manifest import SCHEDULER_MODE_LOOPS, SCHEDULER_MODE_TICK
from kirak.scheduler import scheduler as scheduler_module
from kirak.scheduler.router import get_router
from kirak.scheduler.scheduler import NOTIFY_TIMEOUT_S, SchedulerModule, _post_next_due

URL = "https://studio.example.test/api/scheduler/update-due"
TOKEN = "tenant-token"
NEXT = 1_800_000_000


def _module(mode=SCHEDULER_MODE_TICK, url=URL):
    module = SchedulerModule()
    module._config = SimpleNamespace(mode=mode, next_due_webhook_url=url)
    module._logger = MagicMock()
    return module


def _recording_post(monkeypatch, calls):
    async def fake_post(url, token, next_due):
        calls.append((url, token, next_due))

    monkeypatch.setattr(scheduler_module, "_post_next_due", fake_post)


async def test_tick_mode_posts_the_next_due_with_the_tenant_token(monkeypatch):
    monkeypatch.setenv("KIRAK_SCHEDULER_TICK_TOKEN", TOKEN)
    calls = []
    _recording_post(monkeypatch, calls)

    await _module().notify_next_due(NEXT)

    assert calls == [(URL, TOKEN, NEXT)]


async def test_loops_mode_sends_nothing(monkeypatch):
    calls = []
    _recording_post(monkeypatch, calls)

    await _module(mode=SCHEDULER_MODE_LOOPS).notify_next_due(NEXT)

    assert calls == []


async def test_no_url_sends_nothing(monkeypatch):
    calls = []
    _recording_post(monkeypatch, calls)

    await _module(url="").notify_next_due(NEXT)

    assert calls == []


async def test_an_unreachable_studio_is_logged_and_does_not_raise(monkeypatch):
    async def unreachable(url, token, next_due):
        raise httpx.ConnectError("studio unreachable")

    monkeypatch.setattr(scheduler_module, "_post_next_due", unreachable)
    module = _module()

    await module.notify_next_due(NEXT)

    module.logger.warning.assert_called_once()


async def test_a_refused_notify_is_logged_and_does_not_raise(monkeypatch):
    transport = httpx.MockTransport(lambda request: httpx.Response(401))

    async def refused(url, token, next_due):
        await _post_next_due(url, token, next_due, transport=transport)

    monkeypatch.setattr(scheduler_module, "_post_next_due", refused)
    module = _module()

    await module.notify_next_due(NEXT)

    module.logger.warning.assert_called_once()


async def test_a_slow_notify_is_cut_off_at_the_timeout(monkeypatch):
    async def hanging(url, token, next_due):
        await asyncio.sleep(NOTIFY_TIMEOUT_S * 5)

    monkeypatch.setattr(scheduler_module, "_post_next_due", hanging)
    module = _module()

    started = time.monotonic()
    await module.notify_next_due(NEXT)
    elapsed = time.monotonic() - started

    assert elapsed < NOTIFY_TIMEOUT_S + 0.5
    module.logger.warning.assert_called_once()


async def test_the_post_carries_the_body_and_the_token_header():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["token"] = request.headers.get("x-kirak-tick-token")
        seen["body"] = request.read()
        return httpx.Response(200)

    await _post_next_due(URL, TOKEN, NEXT, transport=httpx.MockTransport(handler))

    assert seen["url"] == URL
    assert seen["token"] == TOKEN
    assert json.loads(seen["body"]) == {"next_due": NEXT}


def _scheduler(mode=SCHEDULER_MODE_TICK):
    scheduler = MagicMock()
    scheduler.config = SimpleNamespace(mode=mode, default_queue="default", min_interval_seconds=900)
    scheduler._auth = None
    scheduler._database_backend.return_value = object()
    scheduler._database_provider_name.return_value = "db"
    scheduler._kirak_instance = AsyncMock()
    scheduler.enqueue = AsyncMock(return_value={"data": {"job_id": "7", "provider": "db", "run_at": 1}})
    scheduler.next_due = AsyncMock(return_value=1234)
    scheduler.notify_next_due = AsyncMock()
    return scheduler


def _client(scheduler):
    router = get_router(scheduler)
    app = FastAPI()
    app.include_router(router, prefix="/scheduler")
    for route in router.routes:
        for dep in route.dependant.dependencies:
            if dep.call.__name__ == "_admin_or_system":
                app.dependency_overrides[dep.call] = lambda: None
    return TestClient(app)


def test_a_tick_mode_enqueue_notifies_the_next_due():
    scheduler = _scheduler()
    client = _client(scheduler)

    response = client.post("/scheduler/enqueue", json={"task": "t"})

    assert response.status_code == 200, response.text
    scheduler.notify_next_due.assert_awaited_once_with(1234)


def test_loops_mode_writes_do_not_notify():
    scheduler = _scheduler(mode=SCHEDULER_MODE_LOOPS)
    client = _client(scheduler)

    response = client.post("/scheduler/enqueue", json={"task": "t"})

    assert response.status_code == 200, response.text
    scheduler.notify_next_due.assert_not_awaited()


def test_the_enqueue_route_leaves_its_notify_to_the_header(monkeypatch):
    # The route notifies once through its header; the enqueue it calls must not announce again
    scheduler = _scheduler()
    client = _client(scheduler)

    client.post("/scheduler/enqueue", json={"task": "t"})

    assert scheduler.enqueue.call_args.args[0]["_announce"] is False


def _enqueuing_module(mode=SCHEDULER_MODE_TICK, url=URL):
    module = _module(mode=mode, url=url)
    module._config = SimpleNamespace(
        mode=mode, next_due_webhook_url=url, default_queue="default", queues=[], max_retries=3,
    )
    backend = AsyncMock()
    backend.enqueue = AsyncMock(return_value=7)
    module._get_backend = lambda name=None: backend
    module._providers = SimpleNamespace(default="db")
    module._registry = {"t": None}
    module._run_as = {}
    module.run_hooks = AsyncMock(side_effect=lambda model, hook, payload, user, **kwargs: payload)
    module.next_due = AsyncMock(return_value=NEXT)
    return module


async def test_an_enqueue_from_code_notifies_the_next_due(monkeypatch):
    monkeypatch.setenv("KIRAK_SCHEDULER_TICK_TOKEN", TOKEN)
    calls = []
    _recording_post(monkeypatch, calls)

    await _enqueuing_module().enqueue({"task": "t"})

    assert calls == [(URL, TOKEN, NEXT)]


async def test_an_internal_enqueue_does_not_notify(monkeypatch):
    calls = []
    _recording_post(monkeypatch, calls)

    await _enqueuing_module().enqueue({"task": "t", "_announce": False})

    assert calls == []


async def test_a_failed_next_due_hint_does_not_fail_the_enqueue(monkeypatch):
    calls = []
    _recording_post(monkeypatch, calls)
    module = _enqueuing_module()
    module.next_due = AsyncMock(side_effect=RuntimeError("database unreachable"))

    result = await module.enqueue({"task": "t"})

    assert result["data"]["job_id"] == 7
    assert calls == []
    module.logger.exception.assert_called_once()


async def test_a_loops_mode_enqueue_does_not_notify(monkeypatch):
    calls = []
    _recording_post(monkeypatch, calls)

    await _enqueuing_module(mode=SCHEDULER_MODE_LOOPS).enqueue({"task": "t"})

    assert calls == []


async def test_a_notify_that_fails_once_is_retried_and_delivered(monkeypatch):
    attempts = []

    async def flaky(url, token, next_due):
        attempts.append(next_due)
        if len(attempts) == 1:
            raise httpx.ConnectError("blip")

    monkeypatch.setattr(scheduler_module, "_post_next_due", flaky)
    module = _module()

    await module.notify_next_due(NEXT)

    assert attempts == [NEXT, NEXT]
    module.logger.warning.assert_not_called()


async def test_two_failed_notifies_are_logged_once_and_stay_inside_the_budget(monkeypatch):
    async def unreachable(url, token, next_due):
        raise httpx.ConnectError("studio down")

    monkeypatch.setattr(scheduler_module, "_post_next_due", unreachable)
    module = _module()

    started = time.monotonic()
    await module.notify_next_due(NEXT)
    elapsed = time.monotonic() - started

    assert elapsed < NOTIFY_TIMEOUT_S + 0.5
    module.logger.warning.assert_called_once()

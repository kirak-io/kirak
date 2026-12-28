# SPDX-License-Identifier: Apache-2.0
"""POST /_kirak/scheduler/tick: token auth, rate limit, mounted only in tick mode."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kirak.core.manifest import SCHEDULER_MODE_LOOPS, SCHEDULER_MODE_TICK
from kirak.scheduler.router import TICK_PATH, TICK_RATE_LIMIT, TICK_TOKEN_HEADER, get_tick_router
from kirak.scheduler.scheduler import SchedulerModule

TOKEN = "tenant-tick-token"
TICK_TOKEN_ENV = "KIRAK_SCHEDULER_TICK_TOKEN"


def _client(next_due=123):
    scheduler = MagicMock()
    scheduler.run_once = AsyncMock(return_value=next_due)
    app = FastAPI()
    app.include_router(get_tick_router(scheduler))
    return TestClient(app), scheduler


def _post(client, token=TOKEN, budget=None):
    headers = {TICK_TOKEN_HEADER: token} if token is not None else {}
    params = {"budget_s": budget} if budget is not None else {}
    return client.post(TICK_PATH, headers=headers, params=params)


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setenv(TICK_TOKEN_ENV, TOKEN)
    return TOKEN


def test_no_configured_token_answers_404_and_runs_nothing(monkeypatch):
    monkeypatch.delenv(TICK_TOKEN_ENV, raising=False)
    client, scheduler = _client()

    assert _post(client, token=TOKEN).status_code == 404
    scheduler.run_once.assert_not_awaited()


def test_wrong_token_answers_401_and_runs_nothing(token):
    client, scheduler = _client()

    assert _post(client, token="wrong").status_code == 401
    assert _post(client, token=None).status_code == 401
    scheduler.run_once.assert_not_awaited()


def test_right_token_runs_a_tick_and_returns_next_due(token):
    client, scheduler = _client(next_due=456)

    response = _post(client)

    assert response.status_code == 200
    assert response.json() == {"ok": True, "next_due": 456}
    scheduler.run_once.assert_awaited_once_with(25.0)


def test_budget_is_clamped_to_the_request_limit(token):
    client, scheduler = _client()

    _post(client, budget=999)
    _post(client, budget=-5)

    assert [c.args[0] for c in scheduler.run_once.await_args_list] == [25.0, 0.1]


def test_the_route_is_rate_limited(token):
    client, _ = _client()

    statuses = [_post(client).status_code for _ in range(TICK_RATE_LIMIT + 1)]

    assert statuses == [200] * TICK_RATE_LIMIT + [429]


def test_throttled_requests_with_a_wrong_token_are_still_counted(token):
    client, _ = _client()

    statuses = [_post(client, token="guess").status_code for _ in range(TICK_RATE_LIMIT + 1)]

    assert statuses[-1] == 429


def test_a_flood_of_wrong_tokens_does_not_block_a_valid_tick(token):
    client, scheduler = _client(next_due=456)
    for _ in range(TICK_RATE_LIMIT + 1):
        _post(client, token="guess")

    response = _post(client)

    assert response.status_code == 200
    scheduler.run_once.assert_awaited_once()


def test_the_route_is_mounted_only_in_tick_mode(token):
    loops = SchedulerModule()
    loops._config = SimpleNamespace(mode=SCHEDULER_MODE_LOOPS)
    tick = SchedulerModule()
    tick._config = SimpleNamespace(mode=SCHEDULER_MODE_TICK)

    loops_app, tick_app = FastAPI(), FastAPI()
    loops.after_mount(loops_app)
    tick.after_mount(tick_app)

    # With a token set, a mounted route answers 401 to a wrong token; an absent one answers 404
    assert TestClient(loops_app).post(TICK_PATH, headers={TICK_TOKEN_HEADER: "x"}).status_code == 404
    assert TestClient(tick_app).post(TICK_PATH, headers={TICK_TOKEN_HEADER: "x"}).status_code == 401

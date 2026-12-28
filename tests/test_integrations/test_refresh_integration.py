# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""IN5.8: two workers refresh the same connection at once, on MySQL, PostgreSQL and SQLite. Each worker is its own
IntegrationsModule with its own database pool and its own in-process refresh lock, so the database lease
(`refresh_lease_until`) is the only thing they share, as with two processes. The fake provider answers the
refresh after a delay, so both calls arrive while the first refresh is still in flight.

Requires KIRAK_INTEGRATION=1 and tests/docker-compose.yml running for MySQL and PostgreSQL."""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
import pytest_asyncio

from kirak.cli.ddl import generate_create_table
from kirak.core import http
from kirak.core.exceptions import KirakException
from kirak.integrations import store
from tests.db_engines import ENGINES, connect_config
from tests.test_integrations.test_connect_flow import GITHUB, env, make_module  # noqa: F401  (fixture)

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

MODELS_FILE = Path(__file__).parents[2] / "kirak" / "integrations" / "integrations_models.json"
TABLE = "integration_connections"
EPOCH = datetime(1970, 1, 1)
TOKEN_PATH = "/login/oauth/access_token"
REFRESH_DELAY = 0.3


def _models() -> dict:
    models = json.loads(MODELS_FILE.read_text(encoding="utf-8"))
    for config in models.values():
        for field in config["schema"].values():
            field.pop("foreign_key", None)
            field.pop("relationship", None)
    return models


MODELS = _models()


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _sql(db, statement):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement)


class SlowProvider:
    """GitHub's token endpoint, answering a refresh after REFRESH_DELAY; `refreshes` lists the refresh tokens sent.
    `answers` is the list of (status, body) the next refreshes get, in order; the API path answers 200."""

    def __init__(self):
        self.refreshes = []
        self.api_tokens = []
        self.answers = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == TOKEN_PATH:
            form = dict(httpx.QueryParams(request.content.decode()))
            self.refreshes.append(form.get("refresh_token"))
            await asyncio.sleep(REFRESH_DELAY)
            status, body = self.answers.pop(0)
            return httpx.Response(status, json=body)
        self.api_tokens.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"id": 42})


@pytest.fixture
def slow_provider(monkeypatch):
    fake = SlowProvider()
    real_client = http.client

    def client(**kwargs):
        return real_client(**{**kwargs, "transport": httpx.MockTransport(fake)})

    monkeypatch.setattr(http, "client", client)
    return fake


@pytest_asyncio.fixture(params=ENGINES)
async def workers(request, env, tmp_path_factory, monkeypatch):  # noqa: F811
    """Two IntegrationsModule workers on one database, each with its own pool and engine, and the row id of one
    GitHub connection whose access token has expired."""
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine

    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    config = connect_config(request.param, tmp_path_factory, pool_max=4)
    pools = [create_database_driver(request.param, dict(config)) for _ in range(2)]
    for db in pools:
        await db.connect()
    await _sql(pools[0], f"DROP TABLE IF EXISTS {TABLE}")
    for statement in generate_create_table(TABLE, MODELS[TABLE], request.param).split(";\n"):
        if statement.strip():
            await _sql(pools[0], statement)
    modules = []
    for db in pools:
        module = make_module(env, {"github": GITHUB})
        module._kirak = CrudEngine(models=MODELS, db_pool=db, auth=None)
        modules.append(module)
    credentials = {"access_token": "gho_old", "refresh_token": "rt-1", "token_type": "bearer"}
    row_id = await store.save(modules[0]._kirak, None, {
        "integration": "github", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "account_id": "42", "account_label": "octo", "status": "active",
        "scopes": "repo", "connection_values": None, "last_error": None, "version": 1,
        "expires_at": _now() - timedelta(hours=1), "refreshed_at": _now() - timedelta(hours=2),
        "refresh_lease_until": EPOCH, **store.sealed(credentials, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "github", "42", {}),
    })
    yield modules, row_id
    await _sql(pools[0], f"DROP TABLE IF EXISTS {TABLE}")
    for db in pools:
        await db.disconnect()


async def _both_call(modules):
    """Both workers call the API through the client at the same time; each result is the response or the error."""
    return await asyncio.gather(*(module.get("github", "/user", user_id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007") for module in modules),
                                return_exceptions=True)


async def _row(module, row_id):
    return (await store.find(module._kirak, {"id": row_id}))[0]


class TestTwoWorkers:
    async def test_one_refresh_reaches_the_provider_and_both_calls_use_the_new_token(self, workers, slow_provider):
        modules, row_id = workers
        slow_provider.answers = [(200, {"access_token": "gho_new", "token_type": "bearer", "expires_in": 3600})]
        results = await _both_call(modules)
        assert all(isinstance(result, httpx.Response) for result in results), results
        assert slow_provider.refreshes == ["rt-1"]
        assert slow_provider.api_tokens == ["Bearer gho_new", "Bearer gho_new"]
        row = await _row(modules[0], row_id)
        assert row["version"] == 2 and row["status"] == "active"
        assert row["refresh_lease_until"] <= _now()
        assert store.read_credentials(row)["access_token"] == "gho_new"

    async def test_a_rotated_refresh_token_is_not_spent_twice(self, workers, slow_provider):
        """The damage the lease prevents: with rotation, a second refresh would send the spent rt-1, the provider
        would answer invalid_grant, and the connection would need the user to connect again."""
        modules, row_id = workers
        slow_provider.answers = [
            (200, {"access_token": "gho_new", "refresh_token": "rt-2", "token_type": "bearer", "expires_in": 3600}),
            (400, {"error": "invalid_grant"}),
        ]
        results = await _both_call(modules)
        assert all(isinstance(result, httpx.Response) for result in results), results
        assert slow_provider.refreshes == ["rt-1"]
        row = await _row(modules[0], row_id)
        assert row["status"] == "active" and row["version"] == 2
        assert store.read_credentials(row)["refresh_token"] == "rt-2"

    async def test_when_the_winner_fails_for_a_while_the_other_takes_the_lease(self, workers, slow_provider):
        """The first refresh gets a 503: its worker releases the lease and its call fails as unavailable; the waiting
        worker then takes the lease, refreshes, and its call goes through. One write follows."""
        modules, row_id = workers
        slow_provider.answers = [
            (503, {"error": "temporarily_unavailable"}),
            (200, {"access_token": "gho_new", "token_type": "bearer", "expires_in": 3600}),
        ]
        results = await _both_call(modules)
        failed = [result for result in results if isinstance(result, KirakException)]
        succeeded = [result for result in results if isinstance(result, httpx.Response)]
        assert len(failed) == 1 and len(succeeded) == 1, results
        assert slow_provider.refreshes == ["rt-1", "rt-1"]
        assert slow_provider.api_tokens == ["Bearer gho_new"]
        row = await _row(modules[0], row_id)
        assert row["version"] == 2 and row["status"] == "active"
        assert store.read_credentials(row)["access_token"] == "gho_new"

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The auth routes' fixed rate limits hold under concurrent requests, on the database
backend (live MySQL, PostgreSQL, SQLite) and on Redis (fakeredis running the real limiter
script, or a live Redis when TEST_REDIS_URL is set).

Requires KIRAK_INTEGRATION=1 and tests/docker-compose.yml; skipped otherwise.
"""
from __future__ import annotations

import asyncio
import os
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from kirak.auth.router import get_router
from kirak.cli.ddl import generate_create_table
from kirak.core.builtin_models import load_builtin_models
from kirak.core.exceptions import AuthenticationError, KirakException
from kirak.core.manifest import RateLimitManifest
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

BACKENDS = (*ENGINES, "redis")
_OK = {"statusCode": 200, "status": "success", "message": "ok", "data": {}}


async def _sql(db, statement):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement)


@pytest_asyncio.fixture(params=BACKENDS)
async def backend(request, tmp_path_factory, monkeypatch):
    """The database driver the limiter writes to (None for Redis), on a fresh counter table."""
    if request.param == "redis":
        url = os.getenv("TEST_REDIS_URL")
        if url:
            import redis.asyncio as aioredis
            client = aioredis.from_url(url, decode_responses=True)
            await client.flushdb()
        else:
            import fakeredis
            client = fakeredis.FakeAsyncRedis(decode_responses=True)
        monkeypatch.setenv("KIRAK_REDIS_URL", url or "redis://fake")
        monkeypatch.setattr("kirak.core.utils.redis_rate_limit.get_redis_client", AsyncMock(return_value=client))
        yield request.param, None
        await client.aclose()
        return

    from kirak.core.database.factory import create_database_driver

    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory, pool_max=10))
    await db.connect()
    await _sql(db, "DROP TABLE IF EXISTS kirak_rate_limits")
    model = load_builtin_models([], {})["kirak_rate_limits"]
    for statement in generate_create_table("kirak_rate_limits", model, request.param).split(";\n"):
        await _sql(db, statement)
    yield request.param, db
    await _sql(db, "DROP TABLE IF EXISTS kirak_rate_limits")
    await db.disconnect()


def _app(db):
    auth = MagicMock()
    auth.kirak.manifest.rate_limit = RateLimitManifest(enabled=True)
    auth.kirak.db = db
    auth.config.cookie_name = ""
    auth.config.refresh_cookie_name = ""
    auth.login = AsyncMock(side_effect=AuthenticationError("Invalid email or password", code="INVALID_CREDENTIALS"))
    auth.request_otp = AsyncMock(return_value=_OK)
    auth.request_reset_password = AsyncMock(return_value=_OK)
    app = FastAPI()

    @app.exception_handler(KirakException)
    async def _handler(request, exc):
        return JSONResponse(status_code=exc.status_code, content={
            "statusCode": exc.status_code, "status": "error", "error": exc.code, "message": exc.message, "data": None})

    app.include_router(get_router(auth), prefix="/auth")
    return app


async def _burst(app, count, path, body_of, ip_of=lambda i: "203.0.113.1"):
    """`count` concurrent POSTs; the status codes."""
    async def one(i):
        transport = ASGITransport(app=app, client=(ip_of(i), 40000 + i))
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            return (await client.post(path, json=body_of(i))).status_code
    return await asyncio.gather(*(one(i) for i in range(count)))


def _assert_admitted(kind, statuses, limit, admitted_status):
    """Never more than the limit; exactly the limit except on MySQL, whose read-back after the
    upsert can see a concurrent request's increment and refuse one early."""
    admitted = statuses.count(admitted_status)
    assert statuses.count(429) == len(statuses) - admitted, statuses
    if kind == "mysql":
        assert 1 <= admitted <= limit, statuses
    else:
        assert admitted == limit, statuses


async def test_login_is_limited_to_5_per_minute_per_ip(backend):
    kind, db = backend
    statuses = await _burst(_app(db), 12, "/auth/login", lambda i: {"email": f"u{i}@x.io", "password": "wrong"})
    _assert_admitted(kind, statuses, 5, 401)


async def test_login_is_limited_to_3_per_minute_per_email(backend):
    kind, db = backend
    statuses = await _burst(_app(db), 8, "/auth/login", lambda i: {"email": "victim@x.io", "password": "wrong"},
                            ip_of=lambda i: f"198.51.100.{i + 1}")  # one email from many IPs
    _assert_admitted(kind, statuses, 3, 401)


async def test_otp_request_is_limited_to_3_per_hour_per_phone(backend):
    kind, db = backend
    statuses = await _burst(_app(db), 8, "/auth/request-otp", lambda i: {"phone_number": "+14155550100"},
                            ip_of=lambda i: f"198.51.100.{i + 1}")
    _assert_admitted(kind, statuses, 3, 200)


async def test_password_reset_request_is_limited_to_3_per_hour_per_email(backend):
    kind, db = backend
    statuses = await _burst(_app(db), 8, "/auth/request-reset-password", lambda i: {"email": "victim@x.io"},
                            ip_of=lambda i: f"198.51.100.{i + 1}")
    _assert_admitted(kind, statuses, 3, 200)


async def test_a_refused_request_says_when_to_retry(backend):
    _, db = backend
    app = _app(db)
    await _burst(app, 3, "/auth/request-otp", lambda i: {"phone_number": "+14155550199"})
    transport = ASGITransport(app=app, client=("203.0.113.9", 41000))
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/auth/request-otp", json={"phone_number": "+14155550199"})
    assert response.status_code == 429
    assert response.json()["error"] == "RATE_LIMIT_EXCEEDED"
    assert 3000 <= int(response.headers["Retry-After"]) <= 3600  # the hour window

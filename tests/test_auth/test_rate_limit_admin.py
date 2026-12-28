# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Tests for the rate limit admin API endpoints, mounted at /admin."""
import pytest
from unittest.mock import AsyncMock, MagicMock
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import AsyncClient, ASGITransport

from kirak.core.admin_router import get_router
from kirak.core.exceptions import KirakException


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_mock_auth(role="admin"):
    mock_auth = MagicMock()
    mock_auth.caller = {"role": role, "user_id": 1}
    return mock_auth


@pytest.fixture(autouse=True)
def _caller_from_mock_auth(monkeypatch):
    """The admin routes resolve the caller with resolve_caller: answer with the mock's caller."""
    async def resolve(auth, request):
        return auth.caller
    monkeypatch.setattr("kirak.auth.operations.get_current_user.resolve_caller", resolve)


def _make_mock_kirak():
    mock_kirak = MagicMock()
    mock_kirak.fetch = AsyncMock(return_value={"data": []})
    mock_kirak.destroy = AsyncMock(return_value={"data": None})
    mock_kirak.manifest.rate_limit.default_window_seconds = 60
    return mock_kirak


def _stub_counter(mock_redis, count, window=60):
    """A mocked Redis counter holding `count` requests made just now, on a `window`-second limit."""
    import time
    now = time.time()
    entries = [(f"m{i}", now) for i in range(count)]
    mock_redis.zrange = AsyncMock(return_value=entries[-1:])
    mock_redis.pttl = AsyncMock(return_value=window * 1000 if count else -2)
    mock_redis.zrangebyscore = AsyncMock(return_value=entries)


def _make_app(mock_auth, mock_kirak=None):
    router = get_router(mock_auth, mock_kirak or _make_mock_kirak())
    app = FastAPI()

    @app.exception_handler(KirakException)
    async def _kirak_handler(request, exc):
        return JSONResponse(status_code=exc.status_code, content={
            "statusCode": exc.status_code, "status": "error",
            "error": exc.code, "message": exc.message, "data": None,
        })

    app.include_router(router, prefix="/admin")
    return app


# ---------------------------------------------------------------------------
# Permission checks
# ---------------------------------------------------------------------------

class TestAdminPermissions:
    async def test_non_admin_list_rejected(self, monkeypatch):
        """Non-admin role must receive 403 on GET /admin/rate-limits."""
        monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
        app = _make_app(_make_mock_auth(role="user"))

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/admin/rate-limits")

        assert response.status_code == 403

    async def test_non_admin_get_rejected(self, monkeypatch):
        """Non-admin role must receive 403 on GET /admin/rate-limits/{key}."""
        monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
        app = _make_app(_make_mock_auth(role="user"))

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/admin/rate-limits/login:ip:1.2.3.4")

        assert response.status_code == 403

    async def test_non_admin_delete_rejected(self, monkeypatch):
        """Non-admin role must receive 403 on DELETE /admin/rate-limits/{key}."""
        monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
        app = _make_app(_make_mock_auth(role="user"))

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.delete("/admin/rate-limits/login:ip:1.2.3.4")

        assert response.status_code == 403

    @pytest.mark.parametrize("role", ["admin", "system"])
    async def test_every_admin_tier_role_allowed(self, monkeypatch, role):
        """The whole admin tier is allowed (kirak.core.access_levels.ADMIN_ROLES), not just admin."""
        monkeypatch.setenv("KIRAK_REDIS_URL", "redis://localhost")
        mock_redis = AsyncMock()
        mock_redis.scan = AsyncMock(return_value=(0, []))
        app = _make_app(_make_mock_auth(role=role))

        import kirak.core.utils.redis_client as _rc_mod
        original = _rc_mod.get_redis_client
        _rc_mod.get_redis_client = AsyncMock(return_value=mock_redis)
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.get("/admin/rate-limits")
        finally:
            _rc_mod.get_redis_client = original
            monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)

        assert response.status_code == 200


# ---------------------------------------------------------------------------
# Redis backend
# ---------------------------------------------------------------------------

class TestAdminRedisBackend:
    async def test_list_returns_keys_and_counts(self, monkeypatch):
        """GET /admin/rate-limits returns a list of {key, count} from Redis."""
        monkeypatch.setenv("KIRAK_REDIS_URL", "redis://localhost")
        mock_redis = AsyncMock()
        mock_redis.scan = AsyncMock(return_value=(0, [b"kirak:rl:login:ip:1.2.3.4"]))
        _stub_counter(mock_redis, 3)
        app = _make_app(_make_mock_auth())

        import kirak.core.utils.redis_client as _rc_mod
        original = _rc_mod.get_redis_client
        _rc_mod.get_redis_client = AsyncMock(return_value=mock_redis)
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.get("/admin/rate-limits")
        finally:
            _rc_mod.get_redis_client = original
            monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)

        assert response.status_code == 200
        data = response.json()["data"]
        assert len(data) == 1
        assert data[0]["key"] == "login:ip:1.2.3.4"
        assert data[0]["count"] == 3

    async def test_list_strips_kirak_rl_prefix_from_key(self, monkeypatch):
        """Displayed key must not include the internal kirak:rl: prefix."""
        monkeypatch.setenv("KIRAK_REDIS_URL", "redis://localhost")
        mock_redis = AsyncMock()
        mock_redis.scan = AsyncMock(return_value=(0, [b"kirak:rl:otp:req:phone:+1234"]))
        _stub_counter(mock_redis, 1)
        app = _make_app(_make_mock_auth())

        import kirak.core.utils.redis_client as _rc_mod
        original = _rc_mod.get_redis_client
        _rc_mod.get_redis_client = AsyncMock(return_value=mock_redis)
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.get("/admin/rate-limits")
        finally:
            _rc_mod.get_redis_client = original
            monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)

        assert response.json()["data"][0]["key"] == "otp:req:phone:+1234"

    async def test_get_existing_key(self, monkeypatch):
        """GET /admin/rate-limits/{key} returns count for a known Redis key."""
        monkeypatch.setenv("KIRAK_REDIS_URL", "redis://localhost")
        mock_redis = AsyncMock()
        _stub_counter(mock_redis, 2)
        app = _make_app(_make_mock_auth())

        import kirak.core.utils.redis_client as _rc_mod
        original = _rc_mod.get_redis_client
        _rc_mod.get_redis_client = AsyncMock(return_value=mock_redis)
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.get("/admin/rate-limits/login:ip:1.2.3.4")
        finally:
            _rc_mod.get_redis_client = original
            monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)

        assert response.status_code == 200
        body = response.json()
        assert body["data"]["key"] == "login:ip:1.2.3.4"
        assert body["data"]["count"] == 2

    async def test_get_unknown_key_returns_404(self, monkeypatch):
        """GET /admin/rate-limits/{key} returns 404 when in-window count=0 (key absent or expired)."""
        monkeypatch.setenv("KIRAK_REDIS_URL", "redis://localhost")
        mock_redis = AsyncMock()
        _stub_counter(mock_redis, 0)
        app = _make_app(_make_mock_auth())

        import kirak.core.utils.redis_client as _rc_mod
        original = _rc_mod.get_redis_client
        _rc_mod.get_redis_client = AsyncMock(return_value=mock_redis)
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.get("/admin/rate-limits/nonexistent:key")
        finally:
            _rc_mod.get_redis_client = original
            monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)

        assert response.status_code == 404

    async def test_delete_resets_key(self, monkeypatch):
        """DELETE /admin/rate-limits/{key} calls Redis delete and returns reset=True."""
        monkeypatch.setenv("KIRAK_REDIS_URL", "redis://localhost")
        mock_redis = AsyncMock()
        mock_redis.delete = AsyncMock(return_value=1)
        app = _make_app(_make_mock_auth())

        import kirak.core.utils.redis_client as _rc_mod
        original = _rc_mod.get_redis_client
        _rc_mod.get_redis_client = AsyncMock(return_value=mock_redis)
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.delete("/admin/rate-limits/login:ip:1.2.3.4")
        finally:
            _rc_mod.get_redis_client = original
            monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)

        assert response.status_code == 200
        assert response.json()["data"]["reset"] is True
        mock_redis.delete.assert_awaited_once_with("kirak:rl:login:ip:1.2.3.4")

    async def test_delete_returns_503_when_redis_unavailable(self, monkeypatch):
        """DELETE /admin/rate-limits/{key} must return 503 when Redis client is None."""
        monkeypatch.setenv("KIRAK_REDIS_URL", "redis://localhost")
        app = _make_app(_make_mock_auth())

        import kirak.core.utils.redis_client as _rc_mod
        original = _rc_mod.get_redis_client
        _rc_mod.get_redis_client = AsyncMock(return_value=None)
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.delete("/admin/rate-limits/login:ip:1.2.3.4")
        finally:
            _rc_mod.get_redis_client = original
            monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)

        assert response.status_code == 503

    @pytest.mark.parametrize("method, path", [
        ("get", "/admin/rate-limits"), ("get", "/admin/rate-limits/login:ip:1.2.3.4"),
        ("delete", "/admin/rate-limits/login:ip:1.2.3.4"),
    ])
    async def test_every_route_answers_503_when_redis_unavailable(self, monkeypatch, method, path):
        """An unreachable Redis is an outage, not "no counters" (200 []) or "not found" (404)."""
        monkeypatch.setenv("KIRAK_REDIS_URL", "redis://localhost")
        app = _make_app(_make_mock_auth())

        import kirak.core.utils.redis_client as _rc_mod
        original = _rc_mod.get_redis_client
        _rc_mod.get_redis_client = AsyncMock(return_value=None)
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await getattr(client, method)(path)
        finally:
            _rc_mod.get_redis_client = original
            monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)

        assert response.status_code == 503
        assert response.json()["error"] == "SERVICE_UNAVAILABLE"


# ---------------------------------------------------------------------------
# DB backend
# ---------------------------------------------------------------------------

class TestAdminWithoutScan:
    """A Redis user shared by several apps may not run SCAN; the listing says so, and
    reading or resetting one counter by its key keeps working."""

    async def _call(self, monkeypatch, method, path):
        from redis.exceptions import NoPermissionError

        monkeypatch.setenv("KIRAK_REDIS_URL", "redis://localhost")
        mock_redis = AsyncMock()
        mock_redis.scan = AsyncMock(side_effect=NoPermissionError("this user has no permissions to run 'scan'"))
        _stub_counter(mock_redis, 2)
        monkeypatch.setattr("kirak.core.utils.redis_client.get_redis_client", AsyncMock(return_value=mock_redis))
        async with AsyncClient(transport=ASGITransport(app=_make_app(_make_mock_auth())),
                               base_url="http://test") as client:
            return await client.request(method, path)

    async def test_the_listing_answers_501(self, monkeypatch):
        response = await self._call(monkeypatch, "GET", "/admin/rate-limits")
        assert response.status_code == 501
        body = response.json()
        assert body["error"] == "LISTING_NOT_SUPPORTED"
        assert "GET or DELETE /admin/rate-limits/{key}" in body["message"]

    async def test_one_counter_still_works(self, monkeypatch):
        response = await self._call(monkeypatch, "GET", "/admin/rate-limits/login:ip:1.2.3.4")
        assert response.status_code == 200 and response.json()["data"]["count"] == 2
        response = await self._call(monkeypatch, "DELETE", "/admin/rate-limits/login:ip:1.2.3.4")
        assert response.status_code == 200


class TestAdminDbBackend:
    async def test_list_returns_rows_from_db(self, monkeypatch):
        """GET /admin/rate-limits (DB path) returns rows via kirak.fetch."""
        monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
        from datetime import datetime, timezone

        rows = [{"key": "login:ip:1.2.3.4", "count": 4, "window_start": datetime.now(timezone.utc)}]
        mock_kirak = _make_mock_kirak()
        mock_kirak.fetch = AsyncMock(return_value={"data": rows})
        app = _make_app(_make_mock_auth(), mock_kirak)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/admin/rate-limits")

        assert response.status_code == 200
        data = response.json()["data"]
        assert len(data) == 1
        assert data[0]["key"] == "login:ip:1.2.3.4"
        assert data[0]["count"] == 4

    async def test_get_existing_key_from_db(self, monkeypatch):
        """GET /admin/rate-limits/{key} (DB path) returns the matching row."""
        monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
        from datetime import datetime, timezone

        rows = [{"key": "otp:req:phone:+1", "count": 2, "window_start": datetime.now(timezone.utc)}]
        mock_kirak = _make_mock_kirak()
        mock_kirak.fetch = AsyncMock(return_value={"data": rows})
        app = _make_app(_make_mock_auth(), mock_kirak)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/admin/rate-limits/otp:req:phone:+1")

        assert response.status_code == 200
        assert response.json()["data"]["count"] == 2
        # Filters go at the top level; a nested {"query": ...} was ignored and returned any key's row.
        mock_kirak.fetch.assert_awaited_once_with("kirak_rate_limits", {"key": "otp:req:phone:+1"})

    async def test_get_missing_key_returns_404_from_db(self, monkeypatch):
        """GET /admin/rate-limits/{key} (DB path) returns 404 when row is absent."""
        monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
        mock_kirak = _make_mock_kirak()
        mock_kirak.fetch = AsyncMock(return_value={"data": []})
        app = _make_app(_make_mock_auth(), mock_kirak)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/admin/rate-limits/no:such:key")

        assert response.status_code == 404

    async def test_delete_calls_kirak_destroy(self, monkeypatch):
        """DELETE /admin/rate-limits/{key} (DB path) calls kirak.destroy and returns reset=True."""
        monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
        mock_kirak = _make_mock_kirak()
        app = _make_app(_make_mock_auth(), mock_kirak)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.delete("/admin/rate-limits/login:ip:9.9.9.9")

        assert response.status_code == 200
        assert response.json()["data"]["reset"] is True
        mock_kirak.destroy.assert_awaited_once_with("kirak_rate_limits", {"key": "login:ip:9.9.9.9"})


# ---------------------------------------------------------------------------
# Response envelope: the same shape as every other Kirak route
# ---------------------------------------------------------------------------

class TestAdminEnvelope:
    @pytest.mark.parametrize("method, path", [
        ("get", "/admin/rate-limits"), ("get", "/admin/rate-limits/k"), ("delete", "/admin/rate-limits/k"),
    ])
    async def test_success_is_the_canonical_envelope(self, monkeypatch, method, path):
        monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
        mock_kirak = _make_mock_kirak()
        mock_kirak.fetch = AsyncMock(return_value={"data": [{"key": "k", "count": 1, "window_start": "t"}]})
        app = _make_app(_make_mock_auth(), mock_kirak)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            body = (await getattr(client, method)(path)).json()

        assert body["statusCode"] == 200 and body["status"] == "success"
        assert body["message"]

    async def test_unknown_key_is_the_canonical_404(self, monkeypatch):
        monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
        app = _make_app(_make_mock_auth())

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/admin/rate-limits/no:such:key")

        body = response.json()
        assert response.status_code == 404
        assert body["status"] == "error" and body["error"] == "NOT_FOUND" and body["message"]


# ---------------------------------------------------------------------------
# Redis counts over each key's own window, with the real limiter script
# ---------------------------------------------------------------------------

class TestAdminRedisWindows:
    @pytest.fixture
    async def redis(self, monkeypatch):
        import fakeredis

        client = fakeredis.FakeAsyncRedis(decode_responses=True)
        monkeypatch.setenv("KIRAK_REDIS_URL", "redis://localhost")
        monkeypatch.setattr("kirak.core.utils.redis_client.get_redis_client", AsyncMock(return_value=client))
        monkeypatch.setattr("kirak.core.utils.redis_rate_limit.get_redis_client", AsyncMock(return_value=client))
        yield client
        await client.aclose()

    async def _hourly_key_with_older_requests(self, redis):
        """Three requests on a 1-hour limit: two of them 40 and 20 minutes ago."""
        import time
        from kirak.core.utils.redis_rate_limit import RedisRateLimiter

        now = time.time()
        await redis.zadd("kirak:rl:crud:reports:fetch:ip:1.2.3.4", {"a": now - 2400, "b": now - 1200})
        await RedisRateLimiter(100, 3600).check("crud:reports:fetch:ip:1.2.3.4")
        return now

    async def test_a_key_is_counted_over_its_own_window(self, redis):
        now = await self._hourly_key_with_older_requests(redis)
        app = _make_app(_make_mock_auth())

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            data = (await client.get("/admin/rate-limits/crud:reports:fetch:ip:1.2.3.4")).json()["data"]

        assert data["count"] == 3  # the default 60 s window counted 1
        assert data["window_seconds"] == 3600
        assert abs(data["reset_at"] - (now - 2400 + 3600)) <= 2  # when the oldest request ages out

    async def test_the_list_uses_each_keys_window(self, redis):
        from kirak.core.utils.redis_rate_limit import RedisRateLimiter

        await self._hourly_key_with_older_requests(redis)
        for _ in range(2):
            await RedisRateLimiter(5, 15).check("login:ip:9.9.9.9")
        app = _make_app(_make_mock_auth())

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            data = (await client.get("/admin/rate-limits")).json()["data"]

        by_key = {item["key"]: item for item in data}
        assert (by_key["crud:reports:fetch:ip:1.2.3.4"]["count"], by_key["crud:reports:fetch:ip:1.2.3.4"]["window_seconds"]) == (3, 3600)
        assert (by_key["login:ip:9.9.9.9"]["count"], by_key["login:ip:9.9.9.9"]["window_seconds"]) == (2, 15)

    async def test_requests_older_than_the_window_are_not_counted(self, redis):
        """Entries the limiter has not yet removed (no request since) are outside the window."""
        import time
        from kirak.core.utils.redis_rate_limit import RedisRateLimiter

        await RedisRateLimiter(5, 15).check("login:ip:8.8.8.8")
        await redis.zadd("kirak:rl:login:ip:8.8.8.8", {"stale": time.time() - 100})
        app = _make_app(_make_mock_auth())

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            data = (await client.get("/admin/rate-limits/login:ip:8.8.8.8")).json()["data"]

        assert data["count"] == 1

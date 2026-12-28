"""Tests for kirak/core/utils/rate_limit.py and auth router rate limit wiring."""
import calendar
import json
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import AsyncClient, ASGITransport

from kirak.auth.router import _AUTH_RATE_LIMITS, get_router
from kirak.core.exceptions import AuthenticationError, KirakException
from kirak.core.manifest import RateLimitManifest
from kirak.core.utils.crud_rate_limit import enforce_rate_limit
from kirak.core.utils.rate_limit import RateLimiter, RateLimitExceeded
from kirak.core.utils.redis_rate_limit import RedisRateLimiter
from tests.conftest import MockDB, MockDialect


class TestRateLimitExceeded:
    def test_stores_retry_after(self):
        exc = RateLimitExceeded(retry_after=30)
        assert exc.retry_after == 30

    def test_str_includes_seconds(self):
        exc = RateLimitExceeded(retry_after=45)
        assert "45" in str(exc)


class _MySQLLike(MockDialect):
    supports_returning = False


class _ReturningLike(MockDialect):
    """PostgreSQL / SQLite: numbered placeholders and RETURNING."""
    supports_returning = True

    def placeholder(self, index: int) -> str:
        return f"${index + 1}"


def _db(row, dialect=None):
    """A MockDB whose cursor returns `row`, the counter after the request was counted."""
    db = MockDB(fetchone_result=row)
    db.dialect = dialect or _MySQLLike()
    db._conn.transaction = MagicMock(side_effect=AssertionError("the limiter needs no transaction"))
    return db


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class TestRateLimiterStatements:
    async def test_returning_dialects_count_in_one_statement(self):
        db = _db({"count": 1, "window_start": _now()}, _ReturningLike())
        await RateLimiter(db, max_requests=5, window_seconds=60).check("k")
        [(sql, params)] = db._cursor.executed
        assert "ON CONFLICT" in sql and "RETURNING count, window_start" in sql
        assert "FOR UPDATE" not in sql
        assert params[0] == "k"

    async def test_mysql_upserts_then_reads_the_row_back(self):
        db = _db({"count": 1, "window_start": _now()})
        await RateLimiter(db, max_requests=5, window_seconds=60).check("k")
        (upsert, _), (select, select_params) = db._cursor.executed
        assert "ON DUPLICATE KEY UPDATE" in upsert
        # count is assigned first: MySQL applies assignments in order.
        assert upsert.index("count = IF") < upsert.index("window_start = IF")
        assert select.startswith("SELECT count, window_start") and select_params == ("k",)


class TestRateLimiterDecision:
    async def test_first_request_is_allowed(self):
        now = _now()
        remaining, reset_ts = await RateLimiter(
            _db({"count": 1, "window_start": now}), max_requests=5, window_seconds=60).check("k")
        assert remaining == 4
        assert reset_ts == calendar.timegm((now + timedelta(seconds=60)).timetuple())

    async def test_the_last_allowed_request_leaves_none(self):
        remaining, _ = await RateLimiter(
            _db({"count": 5, "window_start": _now()}), max_requests=5, window_seconds=60).check("k")
        assert remaining == 0

    async def test_a_request_over_the_limit_raises_until_the_window_ends(self):
        started = _now() - timedelta(seconds=50)
        with pytest.raises(RateLimitExceeded) as exc_info:
            await RateLimiter(
                _db({"count": 6, "window_start": started}), max_requests=5, window_seconds=60).check("k")
        assert 8 <= exc_info.value.retry_after <= 10

    async def test_timezone_aware_window_start_is_normalised(self):
        remaining, _ = await RateLimiter(
            _db({"count": 2, "window_start": datetime.now(timezone.utc)}), max_requests=5, window_seconds=60).check("k")
        assert remaining == 3

    async def test_text_window_start_is_parsed(self):
        """SQLite returns a RETURNING column without its type: the timestamp is text."""
        remaining, _ = await RateLimiter(
            _db({"count": 2, "window_start": "2026-10-14 12:00:00.250000"}, _ReturningLike()),
            max_requests=5, window_seconds=60).check("k")
        assert remaining == 3


# ---------------------------------------------------------------------------
# Apple callback rate limiting wired into the auth router
# ---------------------------------------------------------------------------

def _make_mock_auth_for_rl():
    mock_auth = MagicMock()
    mock_auth.slug = "auth"
    mock_auth.logger = MagicMock()
    mock_auth.kirak.manifest.rate_limit = RateLimitManifest(enabled=True)
    mock_auth.kirak.db = MagicMock()
    mock_auth.config.cookie_name = ""
    mock_auth.config.refresh_cookie_name = ""
    return mock_auth


def _app_with_exception_handler(mock_auth):
    router = get_router(mock_auth)
    app = FastAPI()

    @app.exception_handler(KirakException)
    async def _kirak_handler(request, exc):
        return JSONResponse(status_code=exc.status_code, content={
            "statusCode": exc.status_code, "status": "error",
            "error": exc.code, "message": exc.message, "data": None,
        })

    app.include_router(router, prefix="/auth")
    return app


class TestAuthManifestOverride:
    """Auth _rate_limit uses hardcoded auth constants, not the CRUD manifest defaults."""

    async def test_auth_constants_used_not_manifest_defaults(self, monkeypatch):
        """manifest default_max_requests must not affect auth limits."""
        mock_auth = MagicMock()
        mock_auth.slug = "auth"
        mock_auth.logger = MagicMock()
        mock_auth.kirak.manifest.rate_limit = RateLimitManifest(
            enabled=True,
            default_max_requests=100,
            default_window_seconds=60,
        )
        mock_auth.kirak.db = MagicMock()
        mock_auth.config.cookie_name = ""
        mock_auth.config.refresh_cookie_name = ""
        mock_auth.login = AsyncMock(return_value={"statusCode": 200, "data": {}})

        app = _app_with_exception_handler(mock_auth)
        captured = {}

        async def _fake_enforce(key, max_requests, window_seconds, db=None, logger=None, fail_closed=False, record=True):
            captured[key] = (max_requests, window_seconds)
            return None, {}

        monkeypatch.setattr(
            "kirak.core.utils.crud_rate_limit.enforce_rate_limit", _fake_enforce
        )

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.post("/auth/login", json={"email": "a@b.com", "password": "x"})

        # login:ip: must use the auth constant (5/60), not the manifest CRUD default (100/60)
        ip_key = next((k for k in captured if k.startswith("login:ip:")), None)
        assert ip_key is not None
        assert captured[ip_key] == (5, 60)

        email_key = next((k for k in captured if k.startswith("login:email:")), None)
        assert email_key is not None
        assert captured[email_key] == (3, 60)

    async def test_disabled_manifest_skips_auth_rate_limit(self, monkeypatch):
        """rate_limit.enabled=false in kirak.json must skip auth endpoint limiting."""
        mock_auth = MagicMock()
        mock_auth.slug = "auth"
        mock_auth.logger = MagicMock()
        mock_auth.kirak.manifest.rate_limit = RateLimitManifest(enabled=False)
        mock_auth.kirak.db = MagicMock()
        mock_auth.config.cookie_name = ""
        mock_auth.config.refresh_cookie_name = ""
        mock_auth.login = AsyncMock(return_value={"statusCode": 200, "data": {}})

        app = _app_with_exception_handler(mock_auth)
        enforce_called = []

        async def _fake_enforce(*a, **kw):
            enforce_called.append(True)
            return None, {}

        monkeypatch.setattr(
            "kirak.core.utils.crud_rate_limit.enforce_rate_limit", _fake_enforce
        )

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.post("/auth/login", json={"email": "a@b.com", "password": "x"})

        assert not enforce_called


class TestAppleCallbackRateLimit:
    async def test_apple_callback_returns_429_when_rate_limited(self, monkeypatch):
        """Apple callback route must enforce rate limiting."""
        mock_auth = _make_mock_auth_for_rl()
        app = _app_with_exception_handler(mock_auth)

        async def _fake_enforce(key, max_requests, window_seconds, db=None, logger=None, fail_closed=False, record=True):
            return JSONResponse(
                status_code=429,
                content={"statusCode": 429, "status": "error",
                         "error": "RATE_LIMIT_EXCEEDED",
                         "message": "Too many requests.", "data": None},
                headers={"Retry-After": "60"},
            ), {}

        monkeypatch.setattr(
            "kirak.core.utils.crud_rate_limit.enforce_rate_limit", _fake_enforce
        )

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/auth/apple-id/callback",
                data={"code": "abc", "state": "xyz"},
            )

        assert response.status_code == 429

    async def test_apple_callback_rate_limit_key_includes_client_ip(self, monkeypatch):
        """Rate limit key for Apple callback must include the client IP."""
        mock_auth = _make_mock_auth_for_rl()
        app = _app_with_exception_handler(mock_auth)

        captured_keys = []

        async def _fake_enforce(key, max_requests, window_seconds, db=None, logger=None, fail_closed=False, record=True):
            captured_keys.append(key)
            return JSONResponse(
                status_code=429,
                content={"statusCode": 429, "status": "error",
                         "error": "RATE_LIMIT_EXCEEDED",
                         "message": "Too many requests.", "data": None},
                headers={"Retry-After": "60"},
            ), {}

        monkeypatch.setattr(
            "kirak.core.utils.crud_rate_limit.enforce_rate_limit", _fake_enforce
        )

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.post(
                "/auth/apple-id/callback",
                data={"code": "abc", "state": "xyz"},
            )

        assert len(captured_keys) == 1
        assert captured_keys[0].startswith("social:callback:ip:")


# ---------------------------------------------------------------------------
# Backend fallback: Redis down uses the database; both down refuses auth routes
# ---------------------------------------------------------------------------

def _broken_db():
    db = MagicMock()
    db.acquire.side_effect = ConnectionError("database is down")
    return db


@pytest.fixture
def redis_down(monkeypatch):
    monkeypatch.setenv("KIRAK_REDIS_URL", "redis://redis.invalid:6379/0")
    monkeypatch.setattr("kirak.core.utils.redis_rate_limit.get_redis_client",
                        AsyncMock(side_effect=ConnectionError("redis is down")))


class TestEnforceRateLimitBackends:
    async def test_redis_down_counts_in_the_database(self, redis_down):
        db = _db({"count": 1, "window_start": _now()}, _ReturningLike())
        response, headers = await enforce_rate_limit("crud:m:create:ip:1.2.3.4", 5, 60, db=db)
        assert response is None
        assert headers["X-RateLimit-Remaining"] == "4"
        assert db._cursor.executed

    async def test_redis_down_and_database_down_fails_open_for_other_routes(self, redis_down):
        response, headers = await enforce_rate_limit("payments:checkout:ip:1.2.3.4", 5, 60, db=_broken_db())
        assert response is None
        assert headers == {}

    async def test_redis_down_and_database_down_refuses_auth_routes(self, redis_down):
        response, headers = await enforce_rate_limit(
            "login:ip:1.2.3.4", 5, 60, db=_broken_db(), fail_closed=True)
        assert response.status_code == 503
        assert json.loads(response.body)["error"] == "AUTH_UNAVAILABLE"
        assert headers == {}

    async def test_no_backend_refuses_auth_routes(self, monkeypatch):
        monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
        response, _ = await enforce_rate_limit("login:ip:1.2.3.4", 5, 60, db=None, fail_closed=True)
        assert response.status_code == 503


class TestAuthRoutesFailClosed:
    async def test_login_refused_when_no_limiter_can_count(self, redis_down):
        mock_auth = _make_mock_auth_for_rl()
        mock_auth.kirak.db = _broken_db()
        mock_auth.login = AsyncMock(return_value={"statusCode": 200, "data": {}})
        app = _app_with_exception_handler(mock_auth)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/auth/login", json={"email": "a@b.com", "password": "x"})

        assert response.status_code == 503
        assert response.json()["error"] == "AUTH_UNAVAILABLE"
        mock_auth.login.assert_not_awaited()


# ---------------------------------------------------------------------------
# Checking without counting: the database and Redis limiters
# ---------------------------------------------------------------------------

class TestRateLimiterPeek:
    async def test_peek_refuses_a_key_at_its_limit_without_writing(self):
        db = _db({"count": 5, "window_start": _now()})
        with pytest.raises(RateLimitExceeded):
            await RateLimiter(db, max_requests=5, window_seconds=60).check("k", record=False)
        assert db._cursor.executed
        assert all(sql.startswith("SELECT") for sql, _ in db._cursor.executed)

    async def test_peek_under_the_limit_is_allowed_and_writes_nothing(self):
        db = _db({"count": 4, "window_start": _now()})
        await RateLimiter(db, max_requests=5, window_seconds=60).check("k", record=False)
        assert all(sql.startswith("SELECT") for sql, _ in db._cursor.executed)

    async def test_peek_of_an_expired_window_is_allowed(self):
        db = _db({"count": 9, "window_start": _now() - timedelta(seconds=120)})
        await RateLimiter(db, max_requests=5, window_seconds=60).check("k", record=False)

    async def test_enforce_can_check_without_counting(self):
        db = _db({"count": 5, "window_start": _now()})
        response, _ = await enforce_rate_limit("k", 5, 60, db=db, record=False)
        assert response.status_code == 429
        assert all(sql.startswith("SELECT") for sql, _ in db._cursor.executed)


class TestRedisLimiterRecording:
    async def test_check_records_the_request(self, monkeypatch):
        client = MagicMock()
        client.eval = AsyncMock(return_value=[4, 1000])
        monkeypatch.setattr("kirak.core.utils.redis_rate_limit.get_redis_client", AsyncMock(return_value=client))
        await RedisRateLimiter(5, 60).check("k")
        assert client.eval.await_args.args[-1] == 1

    async def test_peek_runs_the_script_without_recording(self, monkeypatch):
        client = MagicMock()
        client.eval = AsyncMock(return_value=[4, 1000])
        monkeypatch.setattr("kirak.core.utils.redis_rate_limit.get_redis_client", AsyncMock(return_value=client))
        await RedisRateLimiter(5, 60).check("k", record=False)
        assert client.eval.await_args.args[-1] == 0


# ---------------------------------------------------------------------------
# Password login lock per (email, IP) pair
# ---------------------------------------------------------------------------

def _counting_enforce(store):
    """enforce_rate_limit that counts in memory like the database limiter: a counted request
    counts even when refused, and record=False only answers what the request would get."""
    async def _enforce(key, max_requests, window_seconds, db=None, logger=None,
                       fail_closed=False, record=True):
        count = store.get(key, 0) + 1
        if record:
            store[key] = count
        if count > max_requests:
            return JSONResponse(
                status_code=429,
                content={"statusCode": 429, "status": "error", "error": "RATE_LIMIT_EXCEEDED",
                         "message": "Too many requests. Please try again later.", "data": None},
                headers={"Retry-After": "900"},
            ), {}
        return None, {}
    return _enforce


def _checking_login():
    async def _login(params):
        if params["password"] != "right":
            raise AuthenticationError("Invalid email or password", code="INVALID_CREDENTIALS")
        return {"statusCode": 200, "data": {}}
    return AsyncMock(side_effect=_login)


def _login_app(monkeypatch, store):
    """The login route with the email and IP limits out of the way, so only the pair lock acts."""
    monkeypatch.setattr("kirak.core.utils.crud_rate_limit.enforce_rate_limit", _counting_enforce(store))
    for prefix in ("login:ip:", "login:email:"):
        monkeypatch.setitem(_AUTH_RATE_LIMITS, prefix, (1000, 60))
    mock_auth = _make_mock_auth_for_rl()
    mock_auth.login = _checking_login()
    return mock_auth, _app_with_exception_handler(mock_auth)


async def _post_login(app, ip, password):
    transport = ASGITransport(app=app, client=(ip, 50000))
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post("/auth/login", json={"email": "a@b.com", "password": password})


class TestLoginPairLock:
    async def test_five_failed_passwords_lock_the_pair_even_for_the_right_password(self, monkeypatch):
        mock_auth, app = _login_app(monkeypatch, {})
        for _ in range(5):
            assert (await _post_login(app, "203.0.113.7", "wrong")).status_code == 401

        response = await _post_login(app, "203.0.113.7", "right")

        assert response.status_code == 429
        assert response.json()["error"] == "RATE_LIMIT_EXCEEDED"
        assert mock_auth.login.await_count == 5

    async def test_four_failed_passwords_do_not_lock(self, monkeypatch):
        _, app = _login_app(monkeypatch, {})
        for _ in range(4):
            await _post_login(app, "203.0.113.7", "wrong")

        assert (await _post_login(app, "203.0.113.7", "right")).status_code == 200

    async def test_the_lock_does_not_reach_another_ip(self, monkeypatch):
        _, app = _login_app(monkeypatch, {})
        for _ in range(5):
            await _post_login(app, "203.0.113.7", "wrong")

        assert (await _post_login(app, "198.51.100.9", "right")).status_code == 200

    async def test_successful_logins_are_not_counted(self, monkeypatch):
        _, app = _login_app(monkeypatch, {})
        for _ in range(10):
            assert (await _post_login(app, "203.0.113.7", "right")).status_code == 200

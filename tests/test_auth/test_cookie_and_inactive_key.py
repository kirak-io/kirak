# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
A deactivated account's API key is refused (403 ACCOUNT_INACTIVE), as its sign-in is.
In cookie mode the auth cookie authenticates /auth/me and the other signed-in /auth/*
routes, and logout clears the cookie with the attributes it was set with.
"""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request

from kirak.auth.operations import get_current_user as gcu
from kirak.auth.utils.api_key import generate_api_key
from kirak.auth.utils.jwt import generate_access_token
from kirak.core.error_response import create_error_response
from kirak.core.exceptions import AuthenticationError, KirakException

COOKIE = "kk_session"
USER = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "email": "alice@example.com", "role": "user", "is_active": True, "is_verified": True}


@pytest.fixture(autouse=True)
def _no_redis(monkeypatch):
    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)


def _request(headers=(), cookies=None) -> Request:
    raw = [(k.encode(), v.encode()) for k, v in headers]
    if cookies:
        raw.append((b"cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()).encode()))
    return Request({"type": "http", "method": "GET", "path": "/auth/me", "headers": raw})


def _auth(cookie_name=COOKIE, users=(USER,), key_row=None):
    auth = MagicMock()
    auth.config.cookie_name = cookie_name

    async def fetch(model, where=None, **options):
        filters = {**(where or {}), **options}
        if model == "auth_tokens":
            return {"statusCode": 200, "data": [key_row] if key_row else []}
        rows = [dict(u) for u in users if u["id"] == filters.get("id")]
        return {"statusCode": 200, "data": rows}

    auth.kirak.fetch = AsyncMock(side_effect=fetch)
    auth.kirak.update = AsyncMock(return_value={"statusCode": 200})
    return auth


def _token(user=USER):
    return generate_access_token({"id": user["id"], "email": user["email"], "role": user["role"]})


# ---------------------------------------------------------------------------
# API key of a deactivated account
# ---------------------------------------------------------------------------

class TestInactiveApiKey:
    KEY_ROW = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0003", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "token_hash": "h", "token_type": "api_key",
               "expires_at": (datetime.utcnow() + timedelta(days=30)).isoformat()}

    KEY = generate_api_key()[0]

    async def test_a_deactivated_accounts_key_is_refused(self):
        auth = _auth(users=({**USER, "is_active": False},), key_row=self.KEY_ROW)
        with pytest.raises(KirakException) as exc_info:
            await gcu.get_auth_dependency(auth)("posts", _request([("authorization", f"Bearer {self.KEY}")]))
        assert (exc_info.value.code, exc_info.value.status_code) == ("ACCOUNT_INACTIVE", 403)

    async def test_an_active_accounts_key_still_works(self):
        auth = _auth(key_row=self.KEY_ROW)
        caller = await gcu.get_auth_dependency(auth)("posts", _request([("authorization", f"Bearer {self.KEY}")]))
        assert (caller["user_id"], caller["role"]) == ("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "user")

    async def test_a_deactivated_account_is_not_cached(self, monkeypatch):
        monkeypatch.setenv("KIRAK_REDIS_URL", "redis://test")
        client = SimpleNamespace(get=AsyncMock(return_value=None), set=AsyncMock())
        auth = _auth(users=({**USER, "is_active": False},), key_row=self.KEY_ROW)
        with patch("kirak.auth.utils.redis_client.get_redis_client", AsyncMock(return_value=client)), \
                pytest.raises(KirakException):
            await gcu._get_current_user_by_api_key(auth, self.KEY)
        client.set.assert_not_awaited()


# ---------------------------------------------------------------------------
# The auth cookie on the signed-in /auth/* routes
# ---------------------------------------------------------------------------

class TestCookieOnAuthRoutes:
    async def test_me_with_the_cookie_alone(self):
        result = await gcu._get_current_user(_auth(), "auth", {"request": _request(cookies={COOKIE: _token()})})
        assert (result["data"]["user_id"], result["data"]["email"]) == ("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "alice@example.com")

    async def test_the_bearer_header_wins_over_the_cookie(self):
        bob = {**USER, "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "email": "bob@example.com"}
        request = _request([("authorization", f"Bearer {_token(bob)}")], cookies={COOKIE: _token()})
        result = await gcu._get_current_user(_auth(users=(USER, bob)), "auth", {"request": request})
        assert result["data"]["user_id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008"

    async def test_an_invalid_cookie_is_refused(self):
        with pytest.raises(AuthenticationError) as exc_info:
            await gcu._get_current_user(_auth(), "auth", {"request": _request(cookies={COOKIE: "garbage"})})
        assert exc_info.value.code == "INVALID_TOKEN"

    async def test_without_cookie_mode_the_cookie_is_ignored(self):
        request = _request(cookies={COOKIE: _token()})
        with pytest.raises(AuthenticationError) as exc_info:
            await gcu._get_current_user(_auth(cookie_name=""), "auth", {"request": request})
        assert exc_info.value.code == "MISSING_TOKEN"

    @pytest.mark.parametrize("value", ["", "null", "undefined"])
    async def test_an_empty_cookie_is_no_credential(self, value):
        with pytest.raises(AuthenticationError) as exc_info:
            await gcu._get_current_user(_auth(), "auth", {"request": _request(cookies={COOKIE: value})})
        assert exc_info.value.code == "MISSING_TOKEN"


class TestLogoutInCookieMode:
    async def test_the_cookie_is_cleared_with_its_attributes(self, monkeypatch):
        from kirak.auth.auth import Auth
        from kirak.auth.router import get_router

        monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", Fernet.generate_key().decode())
        auth = Auth(kirak=None)
        auth.kirak = MagicMock()
        auth._config = SimpleNamespace(cookie_name=COOKIE, refresh_cookie_name="", cookie_domain="example.com",
                                       jwt_secret_key="test-secret-key-must-be-at-least-32-bytes!!")

        async def op(_auth, _model_name, params=None, current_user=None):
            return {"statusCode": 200, "status": "success", "data": {"deleted_tokens": 1}}

        auth.operations["_logout"] = op
        app = FastAPI()

        @app.exception_handler(KirakException)
        async def _kirak(request, exc):
            return JSONResponse(status_code=exc.status_code, content=create_error_response(exc))

        app.include_router(get_router(auth), prefix="/auth")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post("/auth/logout", json={"token": "refresh"})
        cookie = resp.headers["set-cookie"]
        assert cookie.startswith(f'{COOKIE}=""') or cookie.startswith(f"{COOKIE}=;")
        for attribute in ("Domain=example.com", "HttpOnly", "Max-Age=0", "Path=/", "SameSite=lax", "Secure"):
            assert attribute in cookie, attribute

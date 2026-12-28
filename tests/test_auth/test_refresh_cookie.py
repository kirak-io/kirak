# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""With auth.refresh_cookie_name the refresh token lives only in an HttpOnly cookie scoped to the
auth routes: never in a response body, read back by refresh-token and logout. Real routes on SQLite."""
import json
from pathlib import Path

import pyotp
import pytest_asyncio
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from kirak.auth.auth import Auth
from kirak.auth.router import get_router
from kirak.auth.utils import mfa
from kirak.auth.utils.password import hash_password
from kirak.core.builtin_models import load_builtin_models
from kirak.core.context import as_system
from kirak.core.error_response import create_error_response
from kirak.core.exceptions import KirakException
from kirak.core.manifest import KirakManifest
from tests.db_engines import sqlite_engine

AUTH_MODELS = json.loads((Path(__file__).parents[2] / "kirak" / "auth" / "auth_models.json").read_text())
AUTH_MODELS["kirak_rate_limits"] = load_builtin_models([], {})["kirak_rate_limits"]
PASSWORD = "Correct-Horse-9!"
SECRET = pyotp.random_base32()
REFRESH = "kirak_refresh"
ACCESS = "kirak_access"


async def _env(tmp_path, monkeypatch, refresh_cookie_name):
    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr("kirak.core.utils.crud_rate_limit.enforce_rate_limit", _no_limit)
    engine = await sqlite_engine(tmp_path / "kirak.db", AUTH_MODELS)
    engine.manifest = KirakManifest()
    engine.manifest.auth.cookie_name = ACCESS
    engine.manifest.auth.refresh_cookie_name = refresh_cookie_name
    auth = Auth(kirak=engine)
    engine.auth = auth
    app = FastAPI()

    @app.exception_handler(KirakException)
    async def _handler(_request, exc):
        return JSONResponse(status_code=exc.status_code, content=create_error_response(exc))

    app.include_router(get_router(auth), prefix="/auth")
    with as_system():
        user_id = (await engine.create("users", {
            "email": "alice@x.io",
            "role": "user",
            "is_verified": True,
            "password": await hash_password(PASSWORD, rounds=4),
        }))["data"]["id"]
    # https: the cookies are Secure, so the client's jar sends them only over https.
    client = AsyncClient(transport=ASGITransport(app=app), base_url="https://test")
    return engine, user_id, client


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    engine, user_id, client = await _env(tmp_path, monkeypatch, REFRESH)
    async with client:
        yield engine, user_id, client
    await engine.db.disconnect()


@pytest_asyncio.fixture
async def body_env(tmp_path, monkeypatch):
    engine, user_id, client = await _env(tmp_path, monkeypatch, "")
    async with client:
        yield engine, user_id, client
    await engine.db.disconnect()


async def _no_limit(*_args, **_kwargs):
    return None, {}


async def _login(client, **extra):
    return await client.post("/auth/login", json={"email": "alice@x.io", "password": PASSWORD, **extra})


def _set_cookie(response, name):
    """The Set-Cookie header for name, lowercased."""
    [header] = [h for h in response.headers.get_list("set-cookie") if h.startswith(f"{name}=")]
    return header.lower()


class TestSignIn:
    async def test_the_refresh_token_is_only_a_cookie(self, env):
        _, _, client = env
        response = await _login(client)
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["accessToken"] and "refreshToken" not in data
        header = _set_cookie(response, REFRESH)
        for attribute in ("httponly", "secure", "samesite=strict", "path=/auth", f"max-age={14 * 86400}"):
            assert attribute in header, header
        assert "samesite=lax" in _set_cookie(response, ACCESS)

    async def test_an_mfa_sign_in_gets_the_cookie_at_the_challenge(self, env):
        engine, user_id, client = env
        with as_system():
            await engine.create(mfa.METHODS_MODEL, {
                "user_id": user_id,
                "name": "Phone",
                "totp_secret": mfa._encrypt_totp_secret(SECRET, user_id),
                "confirmed_at": mfa.utc_now(),
                "last_used_step": 0,
            })
        first = await _login(client)
        assert first.status_code == 403 and REFRESH not in client.cookies
        response = await client.post("/auth/mfa/challenge", json={
            "mfa_token": first.json()["details"]["mfa_token"], "code": pyotp.TOTP(SECRET).now()})
        assert response.status_code == 200, response.text
        assert "refreshToken" not in response.json()["data"] and client.cookies.get(REFRESH)


class TestRefresh:
    async def test_the_cookie_refreshes_and_rotates(self, env):
        _, _, client = env
        await _login(client)
        first = client.cookies.get(REFRESH)
        response = await client.post("/auth/refresh-token")
        assert response.status_code == 200, response.text
        assert response.json()["data"]["accessToken"] and "refreshToken" not in response.json()["data"]
        assert client.cookies.get(REFRESH) not in (None, first)

    async def test_without_a_cookie_or_a_body_it_is_refused(self, env):
        _, _, client = env
        response = await client.post("/auth/refresh-token")
        assert response.status_code == 400, response.text


class TestLogout:
    async def test_the_cookie_signs_out_and_both_cookies_are_deleted(self, env):
        _, _, client = env
        await _login(client)
        old = client.cookies.get(REFRESH)
        response = await client.post("/auth/logout")
        assert response.status_code == 200, response.text
        header = _set_cookie(response, REFRESH)
        assert "max-age=0" in header and "path=/auth" in header and "samesite=strict" in header
        assert "max-age=0" in _set_cookie(response, ACCESS)
        again = await client.post("/auth/refresh-token", json={"refreshToken": old})
        assert again.status_code == 401, again.text


class TestOff:
    async def test_without_the_setting_the_refresh_token_stays_in_the_body(self, body_env):
        _, _, client = body_env
        response = await _login(client)
        assert response.json()["data"]["refreshToken"]
        assert not [h for h in response.headers.get_list("set-cookie") if h.startswith(f"{REFRESH}=")]
        refreshed = await client.post("/auth/refresh-token",
                                      json={"refreshToken": response.json()["data"]["refreshToken"]})
        assert refreshed.status_code == 200 and refreshed.json()["data"]["refreshToken"]

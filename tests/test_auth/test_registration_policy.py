# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Every sign-up route -- register, a first phone-code sign-in, a first social sign-in -- obeys
auth.registration and runs the before_register / after_register hooks. Real routes on SQLite."""
import asyncio
import json
from pathlib import Path

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from kirak.auth.auth import Auth
from kirak.auth.router import get_router
from kirak.auth.social import accounts
from kirak.auth.social.pipeline import SocialIdentity
from kirak.core.context import as_system
from kirak.core.error_response import create_error_response
from kirak.core.exceptions import KirakException, PermissionDenied
from kirak.core.manifest import KirakManifest
from tests.db_engines import sqlite_engine

AUTH_MODELS = json.loads((Path(__file__).parents[2] / "kirak" / "auth" / "auth_models.json").read_text())
PHONE = "+14155550001"
PASSWORD = "Correct-Horse-9!"


@pytest_asyncio.fixture(params=["open", "closed"])
async def env(request, tmp_path, monkeypatch):
    """(engine, auth, client, hook calls) with auth.registration set to the param."""
    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr("kirak.core.utils.crud_rate_limit.enforce_rate_limit", _no_limit)
    monkeypatch.setattr("kirak.auth.utils.otp.consume_code", _code_ok)
    engine = await sqlite_engine(tmp_path / "kirak.db", AUTH_MODELS)
    engine.manifest = KirakManifest()
    engine.manifest.base_url = "http://localhost:8000"
    engine.manifest.auth.registration = request.param
    auth = Auth(kirak=engine)
    engine.auth = auth
    calls = []
    auth.hook("before_register")(lambda payload: calls.append(("before", dict(payload))))
    auth.hook("after_register")(lambda result: calls.append(("after", result["data"])))
    app = FastAPI()

    @app.exception_handler(KirakException)
    async def _handler(_request, exc):
        return JSONResponse(status_code=exc.status_code, content=create_error_response(exc))

    app.include_router(get_router(auth), prefix="/auth")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield engine, auth, client, calls
    await engine.db.disconnect()


async def _no_limit(*_args, **_kwargs):
    return None, {}


async def _code_ok(*_args, **_kwargs):
    return True


def _closed(auth):
    return auth.kirak.manifest.auth.registration == "closed"


async def _users(engine):
    with as_system():
        return (await engine.fetch("users", limit=100))["data"]


def _identity(email="new@x.io", uid="gh-1"):
    return SocialIdentity("github", uid, {"email": email, "first_name": "Ada"}, {"access_token": "t"},
                          email_verified=True)


def _refused(response):
    assert response.status_code == 403, response.text
    assert response.json()["error"] == "REGISTRATION_CLOSED"


class TestRegister:
    async def test_the_route(self, env):
        engine, auth, client, calls = env
        response = await client.post("/auth/register", json={"email": "new@x.io", "password": PASSWORD})
        if _closed(auth):
            _refused(response)
            assert await _users(engine) == [] and calls == []
            return
        assert response.status_code == 200, response.text
        assert response.json()["data"]["method"] == "password"
        (_, before), (_, after) = calls
        assert (before["method"], before["email"]) == ("password", "new@x.io")
        assert (after["method"], after["user"]["email"]) == ("password", "new@x.io")

    async def test_app_code_registers_even_when_closed(self, env):
        engine, auth, _, calls = env
        await auth.register({"email": "invited@x.io", "password": PASSWORD})
        assert [u["email"] for u in await _users(engine)] == ["invited@x.io"]
        assert [c[0] for c in calls] == ["before", "after"]


class TestPhone:
    async def test_a_new_number(self, env):
        engine, auth, client, calls = env
        response = await client.post("/auth/verify-otp", json={"phone_number": PHONE, "otp": "123456"})
        if _closed(auth):
            _refused(response)
            assert await _users(engine) == [] and calls == []
            return
        assert response.status_code == 200, response.text
        [user] = await _users(engine)
        assert calls == [("before", {"method": "phone", "phone_number": PHONE}),
                         ("after", {"method": "phone", "user": {
                             "user_id": user["id"], "email": None, "phone_number": PHONE, "first_name": None,
                             "last_name": None, "role": "user", "is_active": True, "is_verified": False,
                             "created_at": calls[1][1]["user"]["created_at"]}})]

    async def test_a_known_number_signs_in_and_runs_no_hook(self, env):
        engine, _, client, calls = env
        with as_system():
            await engine.create("users", {"phone_number": PHONE, "role": "user", "is_active": True})
        response = await client.post("/auth/verify-otp", json={"phone_number": PHONE, "otp": "123456"})
        assert response.status_code == 200, response.text
        assert calls == []

    async def test_a_sync_hook_refuses(self, env):
        engine, auth, client, _ = env

        def invite_only(payload):
            raise PermissionDenied("Sign-up is by invitation")

        auth.hook("before_register")(invite_only)
        response = await client.post("/auth/verify-otp", json={"phone_number": PHONE, "otp": "123456"})
        assert response.status_code == 403
        assert response.json()["error"] == ("REGISTRATION_CLOSED" if _closed(auth) else "PERMISSION_DENIED")
        assert await _users(engine) == []

    async def test_an_async_hook_refuses(self, env):
        engine, auth, client, _ = env
        auth.hook("before_register")(_async_invite_only)
        response = await client.post("/auth/verify-otp", json={"phone_number": PHONE, "otp": "123456"})
        assert response.status_code == 403
        assert response.json()["error"] == ("REGISTRATION_CLOSED" if _closed(auth) else "PERMISSION_DENIED")
        assert await _users(engine) == []


async def _async_invite_only(payload):
    raise PermissionDenied("Sign-up is by invitation")


class TestAsyncHookRefuses:
    async def test_register(self, env):
        engine, auth, client, _ = env
        auth.hook("before_register")(_async_invite_only)
        response = await client.post("/auth/register", json={"email": "new@x.io", "password": PASSWORD})
        assert response.status_code == 403, response.text
        assert response.json()["error"] == ("REGISTRATION_CLOSED" if _closed(auth) else "PERMISSION_DENIED")
        assert await _users(engine) == []

    async def test_social(self, env):
        engine, auth, _, _ = env
        auth.hook("before_register")(_async_invite_only)
        with pytest.raises(KirakException) as exc:
            await accounts.sign_in(auth, _identity())
        assert exc.value.code == ("REGISTRATION_CLOSED" if _closed(auth) else "PERMISSION_DENIED")
        assert await _users(engine) == []

    async def test_a_timeout_refuses_register_with_504(self, env, monkeypatch):
        engine, auth, client, _ = env
        if _closed(auth):
            return

        async def slow_check(payload):
            await asyncio.sleep(100)

        monkeypatch.setattr("kirak.core.base_module._hook_timeout_seconds", 0.01)
        auth.hook("before_register")(slow_check)
        response = await client.post("/auth/register", json={"email": "new@x.io", "password": PASSWORD})
        assert response.status_code == 504, response.text
        assert response.json()["error"] == "HOOK_TIMEOUT"
        assert await _users(engine) == []


class TestSocial:
    async def test_a_new_account(self, env):
        engine, auth, _, calls = env
        if _closed(auth):
            with pytest.raises(KirakException) as exc:
                await accounts.sign_in(auth, _identity())
            assert (exc.value.code, exc.value.status_code) == ("REGISTRATION_CLOSED", 403)
            with as_system():
                assert (await engine.fetch("auth_social"))["data"] == []
            assert await _users(engine) == [] and calls == []
            return
        user = await accounts.sign_in(auth, _identity())
        (_, before), (_, after) = calls
        assert before == {"method": "social", "provider": "github", "email": "new@x.io", "email_verified": True,
                          "first_name": "Ada", "last_name": ""}
        assert (after["method"], after["user"]["user_id"]) == ("social", user["id"])

    async def test_an_existing_account_links_and_runs_no_hook(self, env):
        engine, auth, _, calls = env
        with as_system():
            await engine.create("users", {
                "email": "new@x.io",
                "role": "user",
                "is_active": True,
                "is_verified": True,
            })
        user = await accounts.sign_in(auth, _identity())
        assert user["email"] == "new@x.io" and calls == []

    async def test_a_new_account_without_email(self, env):
        engine, auth, _, calls = env
        identity = SocialIdentity("reddit", "r-1", {"email": ""}, {}, allow_no_email=True)
        if _closed(auth):
            with pytest.raises(KirakException) as exc:
                await accounts.sign_in(auth, identity)
            assert exc.value.code == "REGISTRATION_CLOSED" and await _users(engine) == []
            return
        user = await accounts.sign_in(auth, identity)
        assert [(kind, data["method"]) for kind, data in calls] == [("before", "social"), ("after", "social")]
        assert calls[1][1]["user"]["user_id"] == user["id"]

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A user with MFA on gets no tokens from any sign-in -- password, phone code or social -- until an
MFA code answers the challenge (POST /auth/mfa/challenge). Real routes on SQLite."""
import json
import time
from pathlib import Path

import pyotp
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from kirak.auth.auth import Auth
from kirak.auth.router import get_router
from kirak.auth.utils import mfa, mfa_challenge
from kirak.auth.utils.password import hash_password
from kirak.core.builtin_models import load_builtin_models
from kirak.core.context import as_system
from kirak.core.error_response import create_error_response
from kirak.core.exceptions import KirakException
from tests.db_engines import sqlite_engine

AUTH_MODELS = json.loads((Path(__file__).parents[2] / "kirak" / "auth" / "auth_models.json").read_text())
# The per-user MFA code counter (mfa.count_attempt) needs its table; route rate limits stay off (_no_limit).
AUTH_MODELS["kirak_rate_limits"] = load_builtin_models([], {})["kirak_rate_limits"]
PASSWORD = "Correct-Horse-9!"
SECRET = pyotp.random_base32()


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr("kirak.core.utils.crud_rate_limit.enforce_rate_limit",
                        _no_limit)
    engine = await sqlite_engine(tmp_path / "kirak.db", AUTH_MODELS)
    auth = Auth(kirak=engine)
    engine.auth = auth
    app = FastAPI()

    @app.exception_handler(KirakException)
    async def _handler(_request, exc):
        return JSONResponse(status_code=exc.status_code, content=create_error_response(exc))

    app.include_router(get_router(auth), prefix="/auth")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield engine, auth, client
    await engine.db.disconnect()


async def _no_limit(*_args, **_kwargs):
    return None, {}


async def _user(engine, mfa_on=True):
    with as_system():
        user_id = (await engine.create("users", {
            "email": "alice@x.io",
            "role": "user",
            "is_verified": True,
            "phone_number": "+14155550001",
            "password": await hash_password(PASSWORD, rounds=4),
        }))["data"]["id"]
        if mfa_on:
            token = mfa._encrypt_totp_secret(SECRET, user_id)
            await engine.create(mfa.METHODS_MODEL, {
                "user_id": user_id,
                "name": "Phone",
                "totp_secret": token,
                "confirmed_at": mfa.utc_now(),
                "last_used_step": 0,
            })
    return user_id


def _code(steps_ahead=0):
    return pyotp.TOTP(SECRET).at(int(time.time()) + 30 * steps_ahead)


async def _login(client):
    return await client.post("/auth/login", json={"email": "alice@x.io", "password": PASSWORD})


async def _challenge(client, token, code):
    return await client.post("/auth/mfa/challenge", json={"mfa_token": token, "code": code})


class TestPasswordSignIn:
    async def test_mfa_required_gives_a_token_and_no_session(self, env):
        engine, _, client = env
        await _user(engine)
        response = await _login(client)
        assert response.status_code == 403
        body = response.json()
        assert body["error"] == "MFA_REQUIRED" and body["details"]["mfa_token"]
        assert "accessToken" not in json.dumps(body)

    async def test_the_challenge_gives_the_session(self, env):
        engine, _, client = env
        user_id = await _user(engine)
        token = (await _login(client)).json()["details"]["mfa_token"]
        response = await _challenge(client, token, _code())
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["accessToken"] and data["refreshToken"] and data["user"]["user_id"] == user_id

    async def test_mfa_code_in_the_login_still_works(self, env):
        engine, _, client = env
        await _user(engine)
        response = await client.post("/auth/login", json={"email": "alice@x.io", "password": PASSWORD,
                                                          "mfa_code": _code()})
        assert response.status_code == 200 and response.json()["data"]["accessToken"]

    async def test_without_mfa_login_is_unchanged(self, env):
        engine, _, client = env
        await _user(engine, mfa_on=False)
        assert (await _login(client)).json()["data"]["accessToken"]


class TestTheToken:
    async def test_a_wrong_code_keeps_it_and_a_right_one_spends_it(self, env):
        engine, _, client = env
        await _user(engine)
        token = (await _login(client)).json()["details"]["mfa_token"]
        wrong = await _challenge(client, token, "000000")
        assert wrong.status_code == 401 and wrong.json()["error"] == "INVALID_MFA_CODE"
        assert (await _challenge(client, token, _code())).status_code == 200
        again = await _challenge(client, token, _code(1))
        assert again.status_code == 401 and again.json()["error"] == "INVALID_MFA_TOKEN"

    async def test_an_altered_token_is_refused(self, env):
        engine, _, client = env
        await _user(engine)
        token = (await _login(client)).json()["details"]["mfa_token"]
        forged = mfa_challenge.issue(999).split(".")[0] + "." + token.split(".")[1]
        response = await _challenge(client, forged, _code())
        assert response.status_code == 401 and response.json()["error"] == "INVALID_MFA_TOKEN"

    async def test_an_expired_token_is_refused(self, env, monkeypatch):
        engine, _, client = env
        await _user(engine)
        token = (await _login(client)).json()["details"]["mfa_token"]
        later = time.time() + mfa_challenge.TTL_SECONDS + 1
        monkeypatch.setattr(mfa_challenge.time, "time", lambda: later)
        response = await _challenge(client, token, _code())
        assert response.status_code == 401 and response.json()["error"] == "INVALID_MFA_TOKEN"

    async def test_garbage_is_refused(self, env):
        _, _, client = env
        response = await _challenge(client, "not-a-token", "123456")
        assert response.status_code == 401 and response.json()["error"] == "INVALID_MFA_TOKEN"


class TestOtherSignIns:
    async def test_a_texted_code_needs_mfa_too(self, env, monkeypatch):
        engine, _, client = env
        user_id = await _user(engine)
        with as_system():
            user = (await engine.fetch("users", {"id": user_id}, limit=1))["data"][0]
        monkeypatch.setattr("kirak.auth.operations.verify_otp.verify_and_get_user",
                            _accept_otp(user))
        response = await client.post("/auth/verify-otp", json={"phone_number": "+14155550001", "otp": "123456"})
        assert response.status_code == 403 and response.json()["error"] == "MFA_REQUIRED"
        token = response.json()["details"]["mfa_token"]
        assert (await _challenge(client, token, _code())).json()["data"]["accessToken"]

    async def test_a_social_code_exchange_needs_mfa_and_keeps_flow_and_platform(self, env, monkeypatch):
        engine, _, client = env
        user_id = await _user(engine)
        monkeypatch.setattr("kirak.auth.social.redirect.redeem_code",
                            _redeem({"user_id": user_id, "flow": "popup", "platform": "ios"}))
        response = await client.post("/auth/token/exchange", json={"code": "c", "code_verifier": "v",
                                                                   "redirect_to": "app://x"})
        assert response.status_code == 403 and response.json()["error"] == "MFA_REQUIRED"
        data = (await _challenge(client, response.json()["details"]["mfa_token"], _code())).json()["data"]
        assert data["accessToken"] and data["flow"] == "popup" and data["platform"] == "ios"

    async def test_social_without_mfa_is_unchanged(self, env, monkeypatch):
        engine, _, client = env
        user_id = await _user(engine, mfa_on=False)
        monkeypatch.setattr("kirak.auth.social.redirect.redeem_code", _redeem({"user_id": user_id}))
        response = await client.post("/auth/token/exchange", json={"code": "c", "code_verifier": "v",
                                                                   "redirect_to": "app://x"})
        assert response.status_code == 200 and response.json()["data"]["accessToken"]


def _accept_otp(user):
    async def _verify(_auth, _channel, _destination, _otp):
        return True, user, None
    return _verify


def _redeem(record):
    async def _redeem_code(*_args):
        return record
    return _redeem_code

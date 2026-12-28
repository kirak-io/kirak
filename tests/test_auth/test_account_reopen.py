# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A user who closed their own account reopens it by signing in before its data is deleted.
Real routes; SQLite always, MySQL and PostgreSQL too with KIRAK_INTEGRATION=1 (tests/docker-compose.yml)."""
import json
import os
import time
from datetime import datetime, timedelta, timezone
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
from kirak.auth.utils import mfa, reopen
from kirak.auth.utils.password import hash_password
from kirak.core.builtin_models import load_builtin_models
from kirak.core.context import as_system
from kirak.core.error_response import create_error_response
from kirak.core.exceptions import KirakException
from kirak.core.manifest import KirakManifest
from kirak.core.utils import signing
from tests.db_engines import ENGINES, connect_config, sqlite_engine

AUTH_MODELS = json.loads((Path(__file__).parents[2] / "kirak" / "auth" / "auth_models.json").read_text())
AUTH_MODELS["kirak_rate_limits"] = load_builtin_models([], {})["kirak_rate_limits"]
PASSWORD = "Correct-Horse-9!"
PHONE = "+14155550001"
SECRET = pyotp.random_base32()


async def _engine(name, tmp_path):
    if name == "sqlite":
        return await sqlite_engine(tmp_path / "kirak.db", AUTH_MODELS)
    from kirak.cli.ddl import generate_create_table
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine

    db = create_database_driver(name, connect_config(name, None, pool_max=4))
    await db.connect()
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            for table, config in AUTH_MODELS.items():
                await cur.execute(f"DROP TABLE IF EXISTS {table}")
                for statement in generate_create_table(table, config, name).split(";\n"):
                    if statement.strip():
                        await cur.execute(statement)
    return CrudEngine(models=AUTH_MODELS, db_pool=db, auth=None)


class Mailbox:
    def __init__(self):
        self.sent = []

    def has_provider(self, channel):
        return channel == "email"

    async def send_email(self, message):
        self.sent.append(message)


@pytest_asyncio.fixture(params=ENGINES if os.getenv("KIRAK_INTEGRATION") else ("sqlite",))
async def env(request, tmp_path, monkeypatch):
    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr("kirak.core.utils.crud_rate_limit.enforce_rate_limit", _no_limit)
    monkeypatch.setattr("kirak.auth.utils.otp.consume_code", _code_ok)
    engine = await _engine(request.param, tmp_path)
    engine.manifest = KirakManifest()
    engine.manifest.branding.login_url = "https://app.example.com/login"
    auth = Auth(kirak=engine)
    auth.notifications = Mailbox()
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
            "phone_number": PHONE,
            "password": await hash_password(PASSWORD, rounds=4),
        }))["data"]["id"]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as client:
        yield engine, auth, client, user_id
    await engine.db.disconnect()


async def _no_limit(*_args, **_kwargs):
    return None, {}


async def _code_ok(*_args, **_kwargs):
    return True


async def _close_self(auth, user_id):
    return await auth.close_account({"password": PASSWORD, "_kirak_caller": {"user_id": user_id, "role": "user"}})


async def _user(engine, user_id):
    with as_system():
        return (await engine.fetch("users", {"id": user_id}, limit=1))["data"][0]


async def _login(client, password=PASSWORD):
    return await client.post("/auth/login", json={"email": "alice@x.io", "password": password})


def _offer(response):
    assert response.status_code == 403, response.text
    body = response.json()
    assert body["error"] == "ACCOUNT_CLOSED" and "accessToken" not in json.dumps(body)
    return (body.get("details") or {}).get("reopen_token")


class TestClosing:
    async def test_closing_records_who_and_emails_the_date(self, env):
        engine, auth, _, user_id = env
        result = await _close_self(auth, user_id)
        assert (await _user(engine, user_id))["closed_by"] == str(user_id)
        [mail] = auth.notifications.sent
        assert (mail["to"], mail["template_name"]) == ("alice@x.io", "account_closed")
        assert mail["template_params"]["can_reopen"] is True
        assert mail["template_params"]["login_url"] == "https://app.example.com/login"
        purge_at = datetime.fromisoformat(result["data"]["purge_at"])
        assert mail["template_params"]["purge_date"] == purge_at.strftime("%d %B %Y, %H:%M UTC")

    async def test_an_admin_close_records_the_admin_and_sends_nothing(self, env):
        engine, auth, _, user_id = env
        await auth.close_account({"user_id": user_id, "_kirak_caller": {"user_id": 999, "role": "admin"}})
        assert (await _user(engine, user_id))["closed_by"] == "999"
        assert auth.notifications.sent == []


class TestPasswordSignIn:
    async def test_offer_then_reopen_signs_in(self, env):
        engine, auth, client, user_id = env
        await _close_self(auth, user_id)
        response = await _login(client)
        token = _offer(response)
        details = response.json()["details"]
        assert token and details["reopen_expires_in"] == reopen.TTL_SECONDS and details["purge_at"] and details["closed_at"]
        reopened = await client.post("/auth/reopen-account", json={"reopen_token": token})
        assert reopened.status_code == 200, reopened.text
        assert reopened.json()["data"]["accessToken"]
        user = await _user(engine, user_id)
        assert user["closed_at"] is None and user["purge_at"] is None and user["closed_by"] is None
        assert (await _login(client)).status_code == 200

    async def test_a_token_works_once(self, env):
        _, auth, client, user_id = env
        await _close_self(auth, user_id)
        token = _offer(await _login(client))
        assert (await client.post("/auth/reopen-account", json={"reopen_token": token})).status_code == 200
        again = await client.post("/auth/reopen-account", json={"reopen_token": token})
        assert again.status_code == 401 and again.json()["error"] == "INVALID_REOPEN_TOKEN"

    async def test_a_wrong_password_reveals_nothing(self, env):
        _, auth, client, user_id = env
        await _close_self(auth, user_id)
        response = await _login(client, password="Wrong-Horse-9!")
        assert response.status_code == 401 and response.json()["error"] == "INVALID_CREDENTIALS"

    async def test_an_altered_or_expired_token_is_refused(self, env, monkeypatch):
        _, auth, client, user_id = env
        await _close_self(auth, user_id)
        token = _offer(await _login(client))
        forged = signing.pack(signing.MFA_CHALLENGE, signing.unpack(signing.ACCOUNT_REOPEN, token))
        assert (await client.post("/auth/reopen-account", json={"reopen_token": forged})).status_code == 401
        later = time.time() + reopen.TTL_SECONDS + 1
        monkeypatch.setattr(reopen.time, "time", lambda: later)
        assert (await client.post("/auth/reopen-account", json={"reopen_token": token})).status_code == 401


class TestNoOffer:
    async def test_an_admin_closed_account(self, env):
        _, auth, client, user_id = env
        await auth.close_account({"user_id": user_id, "_kirak_caller": {"user_id": 999, "role": "admin"}})
        assert _offer(await _login(client)) is None

    async def test_reopening_turned_off(self, env):
        engine, auth, client, user_id = env
        engine.manifest.auth.account_reopen = False
        await _close_self(auth, user_id)
        assert _offer(await _login(client)) is None
        assert auth.notifications.sent[0]["template_params"]["can_reopen"] is False

    async def test_the_purge_date_has_passed(self, env):
        engine, auth, client, user_id = env
        await _close_self(auth, user_id)
        past = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=1)
        with as_system():
            await engine.update("users", {"id": user_id}, {"purge_at": past})
        assert _offer(await _login(client)) is None

    async def test_a_deactivated_account(self, env):
        engine, _, client, user_id = env
        with as_system():
            await engine.update("users", {"id": user_id}, {"is_active": False})
        response = await _login(client)
        assert response.status_code == 403 and response.json()["error"] == "ACCOUNT_INACTIVE"


class TestOtherSignIns:
    async def test_mfa_comes_first_then_the_offer(self, env):
        engine, auth, client, user_id = env
        with as_system():
            await engine.create(mfa.METHODS_MODEL, {
                "user_id": user_id,
                "name": "Phone",
                "totp_secret": mfa._encrypt_totp_secret(SECRET, user_id),
                "confirmed_at": mfa.utc_now(),
                "last_used_step": 0,
            })
        await _close_self_with_mfa(auth, user_id)
        first = await _login(client)
        assert first.status_code == 403 and first.json()["error"] == "MFA_REQUIRED"
        challenge = await client.post("/auth/mfa/challenge", json={
            "mfa_token": first.json()["details"]["mfa_token"], "code": pyotp.TOTP(SECRET).at(time.time() + 30)})
        token = _offer(challenge)
        assert token
        assert (await client.post("/auth/reopen-account", json={"reopen_token": token})).status_code == 200

    async def test_a_texted_code(self, env):
        _, auth, client, user_id = env
        await _close_self(auth, user_id)
        response = await client.post("/auth/verify-otp", json={"phone_number": PHONE, "otp": "123456"})
        token = _offer(response)
        assert token
        assert (await client.post("/auth/reopen-account", json={"reopen_token": token})).status_code == 200

    async def test_a_social_sign_in_code_exchange(self, env, monkeypatch):
        _, auth, client, user_id = env
        await _close_self(auth, user_id)

        async def redeem(*_args):
            return {"user_id": user_id, "flow": "popup", "platform": "ios"}

        monkeypatch.setattr("kirak.auth.social.redirect.redeem_code", redeem)
        response = await client.post("/auth/token/exchange", json={"code": "c", "code_verifier": "v",
                                                                   "redirect_to": "app://x"})
        token = _offer(response)
        reopened = await client.post("/auth/reopen-account", json={"reopen_token": token})
        assert reopened.status_code == 200, reopened.text
        assert (reopened.json()["data"]["flow"], reopened.json()["data"]["platform"]) == ("popup", "ios")


async def _close_self_with_mfa(auth, user_id):
    return await auth.close_account({"password": PASSWORD, "mfa_code": pyotp.TOTP(SECRET).now(),
                                     "_kirak_caller": {"user_id": user_id, "role": "user"}})


async def test_restore_clears_who_closed_it(env):
    engine, auth, _, user_id = env
    await _close_self(auth, user_id)
    await auth.restore_account({"user_id": user_id, "_kirak_caller": {"user_id": 999, "role": "admin"}})
    assert (await _user(engine, user_id))["closed_by"] is None

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""One-time codes (kirak/auth/utils/otp.py) on a real SQLite database and on Redis (fakeredis):
a code passes once, wrong guesses end it, parallel guesses cannot pass twice, codes are
kept apart by purpose and user, sends are limited; and the routes that use them: sign-in by
email code (auth.code_sign_in) and verifying an email address by code."""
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
from kirak.auth.utils import otp
from kirak.auth.utils.jwt import generate_access_token
from kirak.core.builtin_models import load_builtin_models
from kirak.core.context import as_system
from kirak.core.exceptions import KirakException, ValidationError
from kirak.core.manifest import KirakManifest
from tests.db_engines import sqlite_engine

AUTH_MODELS = json.loads((Path(__file__).parents[2] / "kirak" / "auth" / "auth_models.json").read_text())
MODELS = {name: AUTH_MODELS[name] for name in ("users", "auth_codes", "auth_tokens", "auth_token_blacklist", "auth_mfa")}
MODELS["kirak_rate_limits"] = load_builtin_models([], {})["kirak_rate_limits"]
PHONE = "+14155552671"
EMAIL = "alice@example.com"
USER_A = "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"
USER_B = "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002"


class Outbox:
    """Notifications stand-in: what was texted and emailed."""

    def __init__(self):
        self.sms = []
        self.emails = []
        self.fail_email = False

    def has_provider(self, channel):
        return channel in ("sms", "email")

    async def send_sms(self, params):
        self.sms.append(params)

    async def send_email(self, params):
        if self.fail_email:
            raise KirakException("mail down", code="EMAIL_ERROR", status_code=502)
        self.emails.append(params)

    def code(self, to):
        for email in reversed(self.emails):
            if email["to"] == to:
                return email["template_params"]["code"]
        for sms in reversed(self.sms):
            if sms["to"] == to:
                return sms["message"].split(" is: ")[1][:6]
        raise AssertionError(f"nothing sent to {to}")


async def _no_limit(*_args, **_kwargs):
    return None, {}


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    """(engine, auth, outbox) on SQLite, without Redis."""
    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr("kirak.core.utils.crud_rate_limit.enforce_rate_limit", _no_limit)
    engine = await sqlite_engine(tmp_path / "kirak.db", MODELS)
    engine.manifest = KirakManifest()
    auth = Auth(kirak=engine)
    engine.auth = auth
    outbox = Outbox()
    auth.notifications = outbox
    yield engine, auth, outbox
    await engine.db.disconnect()


async def _rows(engine, **where):
    with as_system():
        return (await engine.fetch("auth_codes", where, limit=100))["data"]


class TestCodes:
    async def test_a_code_passes_once(self, env):
        _, auth, outbox = env
        await otp.issue_code(auth, "sms", PHONE, "sign_in")
        code = outbox.code(PHONE)
        assert await otp.consume_code(auth, "sms", PHONE, code, "sign_in")
        assert not await otp.consume_code(auth, "sms", PHONE, code, "sign_in")

    async def test_wrong_codes_count_and_end_it(self, env):
        engine, auth, outbox = env
        await otp.issue_code(auth, "sms", PHONE, "sign_in")
        code = outbox.code(PHONE)
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(otp.MAX_ATTEMPTS):
            assert not await otp.consume_code(auth, "sms", PHONE, wrong, "sign_in")
        assert (await _rows(engine, destination=PHONE))[0]["attempts"] == otp.MAX_ATTEMPTS
        assert not await otp.consume_code(auth, "sms", PHONE, code, "sign_in")

    async def test_parallel_right_codes_pass_once(self, env):
        """Two requests with the right code at the same time."""
        _, auth, outbox = env
        await otp.issue_code(auth, "sms", PHONE, "sign_in")
        code = outbox.code(PHONE)
        results = await asyncio.gather(*(otp.consume_code(auth, "sms", PHONE, code, "sign_in") for _ in range(4)))
        assert results.count(True) == 1

    async def test_a_new_code_replaces_the_live_one(self, env):
        engine, auth, outbox = env
        await otp.issue_code(auth, "sms", PHONE, "sign_in")
        first = outbox.code(PHONE)
        await otp.issue_code(auth, "sms", PHONE, "sign_in")
        second = outbox.code(PHONE)
        assert len(await _rows(engine, destination=PHONE)) == 1
        if first != second:
            assert not await otp.consume_code(auth, "sms", PHONE, first, "sign_in")
        assert await otp.consume_code(auth, "sms", PHONE, second, "sign_in")

    async def test_codes_are_kept_apart_by_purpose_and_user(self, env):
        _, auth, outbox = env
        await otp.issue_code(auth, "email", EMAIL, "step_up", user_id=USER_A)
        code = outbox.code(EMAIL)
        assert not await otp.consume_code(auth, "email", EMAIL, code, "step_up", user_id=USER_B)
        assert not await otp.consume_code(auth, "email", EMAIL, code, "sign_in")
        assert not await otp.consume_code(auth, "email", EMAIL, code, "app:other", user_id=USER_A)
        assert await otp.consume_code(auth, "email", EMAIL, code, "step_up", user_id=USER_A)

    async def test_the_row_records_channel_destination_and_purpose(self, env):
        engine, auth, _ = env
        await otp.issue_code(auth, "email", "Alice@Example.COM", "verify_email", user_id=USER_A)
        row = (await _rows(engine, user_id=USER_A))[0]
        assert (row["channel"], row["destination"], row["purpose"]) == ("email", EMAIL, "verify_email")

    async def test_an_email_address_matches_whatever_its_case(self, env):
        _, auth, outbox = env
        await otp.issue_code(auth, "email", "Alice@Example.COM", "sign_in")
        assert await otp.consume_code(auth, "email", "alice@EXAMPLE.com", outbox.code(EMAIL), "sign_in")

    async def test_the_email_names_what_the_code_approves(self, env):
        _, auth, outbox = env
        await auth.issue_code("email", EMAIL, "app:delete_project", user_id=USER_A, label="delete the project")
        sent = outbox.emails[-1]
        assert sent["template_name"] == "otp_code"
        assert sent["template_params"]["label"] == "delete the project"
        assert await auth.consume_code("email", EMAIL, sent["template_params"]["code"], "app:delete_project",
                                       user_id=USER_A)

    async def test_sends_are_limited_per_destination(self, env):
        _, auth, _ = env
        for _ in range(otp.MAX_SENDS_PER_HOUR):
            await otp.issue_code(auth, "sms", PHONE, "sign_in")
        with pytest.raises(KirakException) as exc:
            await otp.issue_code(auth, "sms", PHONE, "sign_in")
        assert (exc.value.status_code, exc.value.code) == (429, "OTP_TOO_MANY_CODES")
        await otp.issue_code(auth, "sms", "+14155552672", "sign_in")

    async def test_a_code_that_was_not_sent_is_dropped(self, env):
        engine, auth, outbox = env
        outbox.fail_email = True
        with pytest.raises(KirakException):
            await otp.issue_code(auth, "email", EMAIL, "sign_in")
        assert await _rows(engine, destination=EMAIL) == []

    @pytest.mark.parametrize("purpose", ["app:x", "step_up", "sign_in", "app:" + "x" * 60])
    def test_valid_purposes(self, purpose):
        otp.check_purpose(purpose)

    @pytest.mark.parametrize("purpose", ["", "app:", "other", "APP:x", "app:" + "x" * 61, None])
    def test_other_purposes_are_a_400(self, purpose):
        with pytest.raises(ValidationError):
            otp.check_purpose(purpose)

    async def test_an_unknown_channel_is_a_400(self, env):
        _, auth, _ = env
        with pytest.raises(ValidationError):
            await otp.issue_code(auth, "whatsapp", PHONE, "sign_in")


@pytest_asyncio.fixture
async def redis_env(env, monkeypatch):
    """env with Redis (fakeredis) holding the codes and counting the sends."""
    fakeredis = pytest.importorskip("fakeredis")
    client = fakeredis.FakeAsyncRedis(decode_responses=True)

    async def _client():
        return client

    monkeypatch.setenv("KIRAK_REDIS_URL", "redis://fake")
    monkeypatch.setattr("kirak.auth.utils.redis_otp.get_redis_client", _client)
    monkeypatch.setattr("kirak.core.utils.redis_rate_limit.get_redis_client", _client)
    yield env


class TestRedis:
    async def test_a_code_passes_once_and_never_reaches_the_table(self, redis_env):
        engine, auth, outbox = redis_env
        await otp.issue_code(auth, "sms", PHONE, "sign_in")
        code = outbox.code(PHONE)
        assert await _rows(engine) == []
        assert await otp.consume_code(auth, "sms", PHONE, code, "sign_in")
        assert not await otp.consume_code(auth, "sms", PHONE, code, "sign_in")

    async def test_wrong_codes_end_it(self, redis_env):
        _, auth, outbox = redis_env
        await otp.issue_code(auth, "sms", PHONE, "sign_in")
        code = outbox.code(PHONE)
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(otp.MAX_ATTEMPTS):
            assert not await otp.consume_code(auth, "sms", PHONE, wrong, "sign_in")
        assert not await otp.consume_code(auth, "sms", PHONE, code, "sign_in")

    async def test_parallel_right_codes_pass_once(self, redis_env):
        _, auth, outbox = redis_env
        await otp.issue_code(auth, "sms", PHONE, "sign_in")
        code = outbox.code(PHONE)
        results = await asyncio.gather(*(otp.consume_code(auth, "sms", PHONE, code, "sign_in") for _ in range(4)))
        assert results.count(True) == 1

    async def test_sends_are_limited(self, redis_env):
        _, auth, _ = redis_env
        for _ in range(otp.MAX_SENDS_PER_HOUR):
            await otp.issue_code(auth, "email", EMAIL, "step_up", user_id=USER_A)
        with pytest.raises(KirakException) as exc:
            await otp.issue_code(auth, "email", EMAIL, "step_up", user_id=USER_A)
        assert exc.value.code == "OTP_TOO_MANY_CODES"


@pytest_asyncio.fixture
async def client(env):
    engine, auth, outbox = env
    app = FastAPI()

    @app.exception_handler(KirakException)
    async def _kirak_handler(_request, exc):
        return JSONResponse(status_code=exc.status_code, content={"code": exc.code, "message": exc.message})

    app.include_router(get_router(auth), prefix="/auth")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield engine, outbox, http


async def _user(engine, **fields):
    with as_system():
        created = await engine.create("users", {"role": "user", "is_active": True, **fields})
    return created["data"]["id"]


async def _fetch_user(engine, **where):
    with as_system():
        return (await engine.fetch("users", where, limit=1))["data"]


def _bearer(user_id):
    return {"Authorization": f"Bearer {generate_access_token({'id': user_id, 'role': 'user'})}"}


class TestSignInRoutes:
    async def test_phone_sign_in_creates_the_account(self, client):
        engine, outbox, http = client
        assert (await http.post("/auth/request-otp", json={"phone_number": "+1 415 555 2671"})).status_code == 200
        response = await http.post("/auth/verify-otp", json={"phone_number": PHONE, "otp": outbox.code(PHONE)})
        assert response.status_code == 200, response.text
        assert response.json()["data"]["user"]["phone_number"] == PHONE

    async def test_email_sign_in_is_off_by_default(self, client):
        _, outbox, http = client
        response = await http.post("/auth/request-otp", json={"email": EMAIL})
        assert (response.status_code, response.json()["code"]) == (403, "CODE_SIGN_IN_DISABLED")
        assert outbox.emails == []

    async def test_email_sign_in_creates_a_verified_account(self, client):
        engine, outbox, http = client
        engine.manifest.auth.code_sign_in = ["sms", "email"]
        assert (await http.post("/auth/request-otp", json={"email": "Alice@Example.com"})).status_code == 200
        response = await http.post("/auth/verify-otp", json={"email": EMAIL, "otp": outbox.code(EMAIL)})
        assert response.status_code == 200, response.text
        user = response.json()["data"]["user"]
        assert user["email"] == EMAIL and response.json()["data"]["accessToken"]
        assert (await _fetch_user(engine, email=EMAIL))[0]["is_verified"] in (True, 1)

    async def test_email_sign_in_answers_the_same_for_a_known_address(self, client):
        engine, outbox, http = client
        engine.manifest.auth.code_sign_in = ["email"]
        user_id = await _user(engine, email=EMAIL)
        new = await http.post("/auth/request-otp", json={"email": "bob@example.com"})
        known = await http.post("/auth/request-otp", json={"email": EMAIL})
        assert new.json() == known.json()
        response = await http.post("/auth/verify-otp", json={"email": EMAIL, "otp": outbox.code(EMAIL)})
        assert response.json()["data"]["user"]["user_id"] == user_id
        assert (await _fetch_user(engine, id=user_id))[0]["is_verified"] in (True, 1)

    async def test_phone_sign_in_can_be_turned_off(self, client):
        engine, _, http = client
        engine.manifest.auth.code_sign_in = ["email"]
        response = await http.post("/auth/request-otp", json={"phone_number": PHONE})
        assert response.json()["code"] == "CODE_SIGN_IN_DISABLED"

    async def test_both_or_neither_is_a_400(self, client):
        _, _, http = client
        assert (await http.post("/auth/request-otp", json={"phone_number": PHONE, "email": EMAIL})).status_code == 400
        assert (await http.post("/auth/request-otp", json={})).status_code == 400


class TestVerifyEmailByCode:
    async def test_a_code_verifies_the_address_once(self, client):
        engine, outbox, http = client
        user_id = await _user(engine, email=EMAIL)
        sent = await http.post("/auth/verify-email/request-code", headers=_bearer(user_id), json={})
        assert sent.status_code == 200, sent.text
        response = await http.post("/auth/verify-email/code", headers=_bearer(user_id),
                                   json={"code": outbox.code(EMAIL)})
        assert response.status_code == 200, response.text
        assert response.json()["data"]["is_verified"] is True
        again = await http.post("/auth/verify-email/request-code", headers=_bearer(user_id), json={})
        assert (again.status_code, again.json()["code"]) == (409, "EMAIL_ALREADY_VERIFIED")

    async def test_a_wrong_code_is_invalid_otp(self, client):
        engine, outbox, http = client
        user_id = await _user(engine, email=EMAIL)
        await http.post("/auth/verify-email/request-code", headers=_bearer(user_id), json={})
        wrong = "000000" if outbox.code(EMAIL) != "000000" else "111111"
        response = await http.post("/auth/verify-email/code", headers=_bearer(user_id), json={"code": wrong})
        assert (response.status_code, response.json()["code"]) == (401, "INVALID_OTP")
        assert (await _fetch_user(engine, id=user_id))[0]["is_verified"] in (False, 0)

    async def test_another_users_code_does_not_verify(self, client):
        engine, outbox, http = client
        alice = await _user(engine, email=EMAIL)
        bob = await _user(engine, email="bob@example.com")
        await http.post("/auth/verify-email/request-code", headers=_bearer(alice), json={})
        response = await http.post("/auth/verify-email/code", headers=_bearer(bob), json={"code": outbox.code(EMAIL)})
        assert response.status_code == 401

    async def test_needs_a_signed_in_user(self, client):
        _, _, http = client
        assert (await http.post("/auth/verify-email/request-code", json={})).status_code == 401


def test_a_database_made_before_auth_codes_migrates_without_a_refusal():
    """An older database still has auth_otp: the migration creates auth_codes, and the auth_otp drop is left
    commented, so nothing is refused and no insert needs the old table's columns."""
    from kirak.cli.diff import compute_diff, kirak_refusals

    old = {name: cfg for name, cfg in AUTH_MODELS.items() if name != "auth_codes"}
    old["auth_otp"] = {"table": "auth_otp", "schema": {
        "phone_number": {"type": "string", "required": True}, "otp_hash": {"type": "string", "required": True},
        "expires_at": {"type": "datetime", "required": True}}}

    assert kirak_refusals(old, AUTH_MODELS, AUTH_MODELS) == []
    for dialect in ("mysql", "postgresql", "sqlite"):
        statements, _ = compute_diff(old, AUTH_MODELS, dialect)
        sql = "\n".join(statements)
        assert "CREATE TABLE IF NOT EXISTS" in sql and "auth_codes" in sql
        assert all(line.lstrip().startswith("--") for line in sql.splitlines() if "auth_otp" in line)

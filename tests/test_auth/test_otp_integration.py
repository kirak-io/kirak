# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Against live MySQL, Postgres and SQLite: phone OTP sign-up, signing in again, and adding a
phone number to an email account, through the HTTP routes and the real auth tables. Also email codes:
signing in by email (auth.code_sign_in), verifying an address by code, and a code used once.

Requires KIRAK_INTEGRATION=1 and tests/docker-compose.yml running.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from kirak.auth.utils.jwt import generate_access_token
from kirak.cli.ddl import generate_create_table
from kirak.core.builtin_models import load_builtin_models
from kirak.core.exceptions import KirakException
from tests.db_engines import ENGINES, connect_config, placeholders

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

AUTH_MODELS = json.loads((Path(__file__).parents[2] / "kirak" / "auth" / "auth_models.json").read_text())
# auth_mfa: an OTP sign-in checks whether the user has MFA on before it issues tokens.
MODELS = {name: AUTH_MODELS[name] for name in ("users", "auth_codes", "auth_tokens", "auth_token_blacklist", "auth_mfa")}
# kirak_rate_limits: the codes sent to a phone are counted (utils/otp.py, MAX_SENDS_PER_HOUR).
MODELS["kirak_rate_limits"] = load_builtin_models([], {})["kirak_rate_limits"]
PHONE = "+14155552671"


async def _sql(db, statement, params=()):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement, params)
            return await cur.fetchall() if statement.lstrip().upper().startswith("SELECT") else None


async def _no_rate_limit(*_args, **_kwargs):
    return None, {}


class _Sms:
    """Notifications stand-in: keeps the last code texted or emailed to each phone or address."""

    def __init__(self):
        self.codes = {}

    def has_provider(self, channel):
        return channel in ("sms", "email")

    async def send_sms(self, params):
        self.codes[params["to"]] = re.search(r"(\d{6})", params["message"]).group(1)
        return {}

    async def send_email(self, params):
        self.codes[params["to"]] = params["template_params"]["code"]
        return {}


@pytest_asyncio.fixture(params=ENGINES)
async def setup(request, tmp_path_factory, monkeypatch):
    """(client, sms, sql, ids): the auth routes on fresh auth tables, with alice and bob signed up by email."""
    from kirak.auth.auth import Auth
    from kirak.auth.router import get_router
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine

    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", Fernet.generate_key().decode())
    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory, pool_max=4))
    await db.connect()
    for name, config in MODELS.items():
        await _sql(db, f"DROP TABLE IF EXISTS {name}")
        for statement in generate_create_table(name, config, request.param).split(";\n"):
            await _sql(db, statement)
    ph = placeholders(request.param, 4)
    ids = {}
    for name in ("alice", "bob"):
        await _sql(db, f"INSERT INTO users (id, email, password, role) VALUES ({ph})",
                   (str(uuid.uuid4()), f"{name}@x.io", "not-a-hash", "user"))
        ids[name] = (await _sql(db, f"SELECT id FROM users WHERE email = '{name}@x.io'"))[0]["id"]

    engine = CrudEngine(models=MODELS, db_pool=db, auth=None)
    engine.manifest.auth.code_sign_in = ["sms", "email"]
    auth = Auth(kirak=engine)
    engine.auth = auth
    sms = _Sms()
    auth.notifications = sms

    app = FastAPI()

    @app.exception_handler(KirakException)
    async def _kirak_handler(_request, exc):
        return JSONResponse(status_code=exc.status_code, content={"code": exc.code, "message": exc.message})

    app.include_router(get_router(auth), prefix="/auth")
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    with patch("kirak.core.utils.crud_rate_limit.enforce_rate_limit", _no_rate_limit):
        yield client, sms, (lambda statement: _sql(db, statement)), ids
    await client.aclose()
    for name in MODELS:
        await _sql(db, f"DROP TABLE IF EXISTS {name}")
    await db.disconnect()


def _bearer(user_id):
    return {"Authorization": f"Bearer {generate_access_token({'id': user_id, 'role': 'user'})}"}


async def _sign_in(client, sms, typed_phone):
    assert (await client.post("/auth/request-otp", json={"phone_number": typed_phone})).status_code == 200
    return await client.post("/auth/verify-otp", json={"phone_number": typed_phone, "otp": sms.codes[PHONE]})


async def test_first_otp_sign_in_creates_the_user_and_the_next_finds_it(setup):
    client, sms, sql, _ = setup
    first = await _sign_in(client, sms, "+1 (415) 555-2671")
    assert first.status_code == 200, first.text
    user = first.json()["data"]["user"]
    assert (user["phone_number"], user["email"]) == (PHONE, None)

    again = await _sign_in(client, sms, PHONE)
    assert again.status_code == 200, again.text
    assert again.json()["data"]["user"]["user_id"] == user["user_id"]
    assert len(await sql(f"SELECT id FROM users WHERE phone_number = '{PHONE}'")) == 1

    me = await client.get("/auth/me", headers={"Authorization": f"Bearer {again.json()['data']['accessToken']}"})
    assert me.status_code == 200, me.text
    assert (me.json()["data"]["phone_number"], me.json()["data"]["email"]) == (PHONE, None)


async def test_email_account_adds_a_phone_and_then_signs_in_with_it(setup):
    client, sms, _, ids = setup
    alice = _bearer(ids["alice"])
    resp = await client.post("/auth/phone/request", headers=alice, json={"phone_number": "+1 415 555 2671"})
    assert resp.status_code == 200, resp.text
    link_code = sms.codes[PHONE]

    # The code adds the phone; it does not sign anyone in.
    stolen = await client.post("/auth/verify-otp", json={"phone_number": PHONE, "otp": link_code})
    assert stolen.status_code == 401
    # Nor does it work for another user.
    other = await client.post("/auth/phone/verify", headers=_bearer(ids["bob"]),
                              json={"phone_number": PHONE, "otp": link_code})
    assert other.status_code == 401

    resp = await client.post("/auth/phone/verify", headers=alice, json={"phone_number": PHONE, "otp": link_code})
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"] == {"user_id": ids["alice"], "phone_number": PHONE}

    signed_in = await _sign_in(client, sms, PHONE)
    assert signed_in.status_code == 200, signed_in.text
    assert signed_in.json()["data"]["user"]["user_id"] == ids["alice"]
    assert signed_in.json()["data"]["user"]["email"] == "alice@x.io"


async def test_a_number_on_another_account_cannot_be_added(setup):
    client, sms, _, ids = setup
    alice = _bearer(ids["alice"])
    await client.post("/auth/phone/request", headers=alice, json={"phone_number": PHONE})
    await client.post("/auth/phone/verify", headers=alice, json={"phone_number": PHONE, "otp": sms.codes[PHONE]})

    resp = await client.post("/auth/phone/request", headers=_bearer(ids["bob"]), json={"phone_number": PHONE})
    assert resp.status_code == 409
    assert resp.json()["code"] == "PHONE_IN_USE"


async def test_a_number_not_in_international_format_is_a_400(setup):
    client, _, _, _ = setup
    resp = await client.post("/auth/request-otp", json={"phone_number": "415 555 2671"})
    assert resp.status_code == 400


async def test_email_sign_in_creates_a_verified_account_and_the_code_works_once(setup):
    client, codes, sql, _ = setup
    assert (await client.post("/auth/request-otp", json={"email": "Carol@X.io"})).status_code == 200
    code = codes.codes["carol@x.io"]
    first = await client.post("/auth/verify-otp", json={"email": "carol@x.io", "otp": code})
    assert first.status_code == 200, first.text
    assert first.json()["data"]["user"]["email"] == "carol@x.io"
    rows = await sql("SELECT is_verified FROM users WHERE email = 'carol@x.io'")
    assert len(rows) == 1 and rows[0]["is_verified"] in (True, 1)
    again = await client.post("/auth/verify-otp", json={"email": "carol@x.io", "otp": code})
    assert again.status_code == 401


async def test_an_email_account_verifies_its_address_by_code(setup):
    client, codes, sql, ids = setup
    alice = _bearer(ids["alice"])
    resp = await client.post("/auth/verify-email/request-code", headers=alice, json={})
    assert resp.status_code == 200, resp.text
    # Bob cannot use Alice's code.
    other = await client.post("/auth/verify-email/code", headers=_bearer(ids["bob"]),
                              json={"code": codes.codes["alice@x.io"]})
    assert other.status_code == 401
    resp = await client.post("/auth/verify-email/code", headers=alice, json={"code": codes.codes["alice@x.io"]})
    assert resp.status_code == 200, resp.text
    rows = await sql("SELECT is_verified FROM users WHERE email = 'alice@x.io'")
    assert rows[0]["is_verified"] in (True, 1)

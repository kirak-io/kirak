# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Closing an account, restoring it inside the window, and purging it after, on a
real SQLite database with the auth models. Also the sign-in paths that refuse a closed or
deactivated account (OTP and social sign-in did not check before)."""
import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import jwt
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from kirak.auth.auth import Auth
from kirak.auth.router import get_router
from kirak.auth.utils.account import check_can_sign_in
from kirak.auth.utils.account_purge import purge_due_accounts
from kirak.auth.utils.api_key import generate_api_key
from kirak.auth.utils.jwt import generate_access_token
from kirak.auth.utils.password import hash_password
from kirak.core.base_module import BaseModule
from kirak.core.context import as_system, user_context
from kirak.core.exceptions import KirakException, ValidationError
from tests.db_engines import sqlite_engine

AUTH_MODELS = json.loads((Path(__file__).parents[2] / "kirak" / "auth" / "auth_models.json").read_text())
PASSWORD = "Correct-Horse-9!"


class FakeModule(BaseModule):
    """Records the account close calls an enabled module receives."""

    def __init__(self, block=None, fail_closed=False):
        self.calls = []
        self.block = block
        self.fail_closed = fail_closed
        super().__init__(slug="fake")

    async def check_account_close(self, user_id):
        self.calls.append(("check", user_id))
        if self.block:
            raise self.block

    async def account_closed(self, user_id):
        self.calls.append(("closed", user_id))
        if self.fail_closed:
            raise RuntimeError("provider down")

    async def purge_account(self, user_id):
        self.calls.append(("purge", user_id))


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", Fernet.generate_key().decode())
    engine = await sqlite_engine(tmp_path / "kirak.db", AUTH_MODELS)
    auth = Auth(kirak=engine)
    engine.auth = auth
    yield engine, auth
    await engine.db.disconnect()


async def _user(engine, email="alice@x.io", password=PASSWORD, role="user", **fields):
    data = {"email": email, "role": role, "is_verified": True, **fields}
    if password:
        data["password"] = await hash_password(password, rounds=4)
    with as_system():
        user_id = (await engine.create("users", data))["data"]["id"]
        await engine.create("auth_tokens", {
            "user_id": user_id,
            "token_hash": f"r{user_id}",
            "token_type": "refresh",
        })
        await engine.create("auth_tokens", {
            "user_id": user_id,
            "token_hash": f"k{user_id}",
            "token_type": "api_key",
        })
    return user_id


async def _row(engine, model, **filters):
    with as_system():
        rows = (await engine.fetch(model, {**filters}, limit=10)).get("data") or []
    return rows


def _caller(user_id, role="user", token=None):
    token = token or generate_access_token({"id": user_id, "email": "x@x.io", "role": role})
    return {"user_id": user_id, "role": role, "token": token}


def _stale_token(user_id):
    issued = datetime.now(timezone.utc) - timedelta(minutes=10)
    return jwt.encode({"sub": str(user_id), "role": "user", "type": "access", "iat": issued,
                       "exp": issued + timedelta(hours=1)}, os.environ["KIRAK_AUTH_JWT_SECRET_KEY"], algorithm="HS256")


def _enable(engine, module):
    engine.enabled_modules = ["fake"]
    engine.fake = module


# ---------------------------------------------------------------------------
# Closing
# ---------------------------------------------------------------------------

async def test_a_user_closes_their_account_with_the_password(env):
    engine, auth = env
    alice = await _user(engine)

    result = (await auth.close_account({"password": PASSWORD, "_kirak_caller": _caller(alice)}))["data"]

    user = (await _row(engine, "users", id=alice))[0]
    assert user["is_active"] in (False, 0) and user["closed_at"] and user["purge_at"]
    window = datetime.fromisoformat(result["purge_at"]) - datetime.fromisoformat(result["closed_at"])
    assert window == timedelta(days=30) and result["purged"] is False
    assert await _row(engine, "auth_tokens", user_id=alice) == []  # sessions and API keys


async def test_a_wrong_password_closes_nothing(env):
    engine, auth = env
    alice = await _user(engine)
    with pytest.raises(KirakException) as exc:
        await auth.close_account({"password": "wrong", "_kirak_caller": _caller(alice)})
    assert exc.value.code == "INVALID_CREDENTIALS"
    assert (await _row(engine, "users", id=alice))[0]["closed_at"] is None


async def test_without_a_password_the_access_token_must_be_fresh(env):
    engine, auth = env
    bob = await _user(engine, email="bob@x.io", password=None)
    with pytest.raises(KirakException) as exc:
        await auth.close_account({"_kirak_caller": _caller(bob, token=_stale_token(bob))})
    assert exc.value.code == "REAUTH_REQUIRED"

    await auth.close_account({"_kirak_caller": _caller(bob)})
    assert (await _row(engine, "users", id=bob))[0]["closed_at"]


async def test_mfa_on_needs_the_code(env):
    engine, auth = env
    alice = await _user(engine)
    with as_system():
        await engine.create("auth_mfa", {
            "user_id": alice,
            "name": "Phone",
            "totp_secret": "x",
            "confirmed_at": datetime(2026, 1, 1),
        })
    with pytest.raises(KirakException) as exc:
        await auth.close_account({"password": PASSWORD, "_kirak_caller": _caller(alice)})
    assert exc.value.code == "MFA_REQUIRED"


async def test_a_user_cannot_choose_the_window_or_close_another_account(env):
    engine, auth = env
    alice, bob = await _user(engine), await _user(engine, email="bob@x.io")
    with pytest.raises(KirakException) as exc:
        await auth.close_account({"password": PASSWORD, "window": "immediate", "_kirak_caller": _caller(alice)})
    assert exc.value.code == "PERMISSION_DENIED"
    with pytest.raises(KirakException) as exc:
        await auth.close_account({"user_id": bob, "_kirak_caller": _caller(alice)})
    assert exc.value.code == "PERMISSION_DENIED"


async def test_an_admin_closes_another_account_immediately(env):
    engine, auth = env
    admin, alice = await _user(engine, email="admin@x.io", role="admin"), await _user(engine)

    result = (await auth.close_account({"user_id": alice, "window": "immediate",
                                        "_kirak_caller": _caller(admin, role="admin")}))["data"]

    assert result["purged"] is True
    assert await _row(engine, "users", id=alice) == []
    assert await _row(engine, "auth_tokens", user_id=alice) == []
    assert await _row(engine, "users", id=admin)  # the admin is untouched


async def test_the_system_closes_with_the_window_from_kirak_json(env):
    engine, auth = env
    alice = await _user(engine)
    auth._config = SimpleNamespace(account_close_window="24h")
    with as_system():
        result = (await auth.close_account({"user_id": alice}))["data"]
    window = datetime.fromisoformat(result["purge_at"]) - datetime.fromisoformat(result["closed_at"])
    assert window == timedelta(hours=24)


async def test_a_closed_account_cannot_be_closed_again(env):
    engine, auth = env
    alice = await _user(engine)
    with as_system():
        await auth.close_account({"user_id": alice})
        with pytest.raises(KirakException) as exc:
            await auth.close_account({"user_id": alice})
    assert exc.value.code == "ACCOUNT_ALREADY_CLOSED"


async def test_a_module_that_blocks_the_close_leaves_the_account_open(env):
    engine, auth = env
    alice = await _user(engine)
    module = FakeModule(block=KirakException("billing", code="ACTIVE_SUBSCRIPTION", status_code=409))
    _enable(engine, module)
    with as_system(), pytest.raises(KirakException) as exc:
        await auth.close_account({"user_id": alice})
    assert exc.value.code == "ACTIVE_SUBSCRIPTION"
    assert (await _row(engine, "users", id=alice))[0]["closed_at"] is None
    assert len(await _row(engine, "auth_tokens", user_id=alice)) == 2


async def test_a_module_failing_after_the_close_does_not_undo_it(env):
    engine, auth = env
    alice = await _user(engine)
    module = FakeModule(fail_closed=True)
    _enable(engine, module)
    with as_system():
        await auth.close_account({"user_id": alice})
    assert module.calls == [("check", alice), ("closed", alice)]
    assert (await _row(engine, "users", id=alice))[0]["closed_at"]


# ---------------------------------------------------------------------------
# Signing in
# ---------------------------------------------------------------------------

async def test_a_closed_account_cannot_sign_in(env):
    engine, auth = env
    alice = await _user(engine)
    with as_system():
        await auth.close_account({"user_id": alice})
    with pytest.raises(KirakException) as exc:
        await auth.login({"email": "alice@x.io", "password": PASSWORD})
    assert (exc.value.code, exc.value.status_code) == ("ACCOUNT_CLOSED", 403)


@pytest.mark.parametrize("user,code", [
    ({"closed_at": "2026-10-19T00:00:00", "is_active": False}, "ACCOUNT_CLOSED"),
    ({"is_active": False}, "ACCOUNT_INACTIVE"),
    ({"is_active": 0}, "ACCOUNT_INACTIVE"),
    ({"is_active": "f"}, "ACCOUNT_INACTIVE"),
])
def test_check_can_sign_in_refuses(user, code):
    with pytest.raises(KirakException) as exc:
        check_can_sign_in(user)
    assert exc.value.code == code


@pytest.mark.parametrize("user", [{"is_active": True}, {"is_active": 1}, {"is_active": None}, {}])
def test_check_can_sign_in_lets_an_active_account_in(user):
    check_can_sign_in(user)


async def test_otp_sign_in_refuses_a_deactivated_account():
    from kirak.auth.operations.verify_otp import _verify_otp
    inactive = {"id": 7, "phone_number": "+14155552671", "is_active": False}
    with patch("kirak.auth.operations.verify_otp.verify_and_get_user", AsyncMock(return_value=(True, inactive, ""))):
        with pytest.raises(KirakException) as exc:
            await _verify_otp(SimpleNamespace(logger=AsyncMock()), "auth",
                              {"phone_number": "+14155552671", "otp": "123456"})
    assert exc.value.code == "ACCOUNT_INACTIVE"


async def test_social_sign_in_writes_nothing_for_a_closed_account(env):
    from kirak.auth.social import accounts
    from kirak.auth.social.pipeline import SocialIdentity
    engine, auth = env
    alice = await _user(engine)
    with as_system():
        await auth.close_account({"user_id": alice})
    identity = SocialIdentity("github", "gh-1", {"email": "alice@x.io"}, {}, email_verified=True)
    with pytest.raises(KirakException) as exc:
        await accounts.sign_in(auth, identity)
    assert exc.value.code == "ACCOUNT_CLOSED"
    assert await _row(engine, "auth_social", user_id=alice) == []  # not linked


async def test_social_sign_in_refuses_a_closed_account():
    from kirak.auth.operations.session import _start_session
    with pytest.raises(KirakException) as exc:
        await _start_session(SimpleNamespace(), {"id": 7, "closed_at": "2026-10-19T00:00:00"}, None, None)
    assert exc.value.code == "ACCOUNT_CLOSED"


# ---------------------------------------------------------------------------
# Restoring
# ---------------------------------------------------------------------------

async def test_an_admin_restores_inside_the_window(env):
    engine, auth = env
    alice = await _user(engine)
    with as_system():
        await auth.close_account({"user_id": alice})
        await auth.restore_account({"user_id": alice})
    user = (await _row(engine, "users", id=alice))[0]
    assert user["is_active"] in (True, 1) and user["closed_at"] is None and user["purge_at"] is None
    check_can_sign_in(user)


async def test_a_user_cannot_restore(env):
    engine, auth = env
    alice = await _user(engine)
    with pytest.raises(KirakException) as exc:
        await auth.restore_account({"user_id": alice, "_kirak_caller": _caller(alice)})
    assert exc.value.code == "PERMISSION_DENIED"


async def test_no_restore_once_the_window_is_over(env):
    engine, auth = env
    alice = await _user(engine)
    past = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=1)
    with as_system():
        await engine.update("users", {"id": alice}, {"closed_at": past, "purge_at": past, "is_active": False})
        with pytest.raises(KirakException) as exc:
            await auth.restore_account({"user_id": alice})
    assert exc.value.code == "ACCOUNT_PURGE_STARTED"


# ---------------------------------------------------------------------------
# Purging
# ---------------------------------------------------------------------------

async def _close_at(engine, user_id, purge_at):
    with as_system():
        await engine.update("users", {"id": user_id}, {
            "closed_at": purge_at - timedelta(days=30),
            "purge_at": purge_at,
            "is_active": False,
        })


async def test_the_sweep_purges_due_accounts_only(env):
    engine, auth = env
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    due = await _user(engine, phone_number="+14155550001")
    waiting = await _user(engine, email="bob@x.io")
    with as_system():
        await engine.create("auth_social", {"provider": "github", "uid": "1", "user_id": due})
        await engine.create("auth_mfa", {"user_id": due, "name": "Phone", "confirmed_at": now})
        await engine.create("auth_mfa_backup_codes", {"user_id": due, "codes": "[]"})
        await engine.create("auth_codes", {"channel": "sms", "destination": "+14155550001", "purpose": "sign_in",
                                         "otp_hash": "h", "expires_at": now})
    await _close_at(engine, due, now - timedelta(minutes=1))
    await _close_at(engine, waiting, now + timedelta(days=1))
    module = FakeModule()
    _enable(engine, module)
    hooked = []
    auth.hook("purge_account")(lambda payload: hooked.append(payload["user_id"]))

    assert await purge_due_accounts(auth) == 1

    assert hooked == [due] and ("purge", due) in module.calls
    assert await _row(engine, "users", id=due) == []
    for model in ("auth_tokens", "auth_social", "auth_mfa", "auth_mfa_backup_codes"):
        assert await _row(engine, model, user_id=due) == []
    assert await _row(engine, "auth_codes", destination="+14155550001") == []
    assert await _row(engine, "users", id=waiting)


async def test_a_failing_hook_keeps_the_account_due(env):
    engine, auth = env
    alice = await _user(engine)
    await _close_at(engine, alice, datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=1))

    def broken(payload):
        raise RuntimeError("app table locked")

    auth.hook("purge_account")(broken)
    assert await purge_due_accounts(auth) == 0
    assert await _row(engine, "users", id=alice)


async def test_one_sweep_purges_every_due_account_past_a_failing_one(env, monkeypatch):
    from kirak.auth.utils import account_purge
    engine, auth = env
    monkeypatch.setattr(account_purge, "PURGE_BATCH", 2)
    past = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=1)
    users = [await _user(engine, email=f"u{i}@x.io") for i in range(5)]
    for user_id in users:
        await _close_at(engine, user_id, past)
    stuck = users[0]

    def refuse_one(payload):
        if payload["user_id"] == stuck:
            raise RuntimeError("app table locked")

    auth.hook("purge_account")(refuse_one)
    assert await purge_due_accounts(auth) == 4
    assert [u["id"] for u in await _row(engine, "users")] == [stuck]


async def test_payments_refuses_with_a_message_for_the_user_and_cancels_nothing():
    from kirak.payments.payments import Payments
    rows = {"subscriptions": [{"subscription_id": "sub_1", "status": "active"},
                              {"subscription_id": "sub_2", "status": "CANCELED"}],
            "merchant_accounts": []}
    crud = SimpleNamespace(fetch=AsyncMock(side_effect=lambda model, _f, **_options: {"data": rows[model]}),
                           update=AsyncMock(), destroy=AsyncMock())
    with pytest.raises(KirakException) as exc:
        await Payments.check_account_close(SimpleNamespace(_kirak=crud), 7)
    assert (exc.value.code, exc.value.status_code, exc.value.details) == (
        "ACTIVE_SUBSCRIPTION", 409, {"subscription_ids": ["sub_1"]})
    assert exc.value.message.startswith("You have active subscriptions. Cancel them first")
    crud.update.assert_not_called()

    rows["subscriptions"] = [{"subscription_id": "sub_1", "status": "CANCELED"}]
    await Payments.check_account_close(SimpleNamespace(_kirak=crud), 7)  # cancelled: the close may go on


class FakeScheduler:
    def __init__(self):
        self.crons = {}

    def cron(self, expression, *, name=None):
        def register(func):
            self.crons[name] = (expression, func)
            return func
        return register


async def test_with_the_scheduler_the_sweep_is_a_nightly_cron(env):
    engine, auth = env
    alice = await _user(engine)
    await _close_at(engine, alice, datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=1))
    engine.scheduler = FakeScheduler()

    auth.start_account_purge(["scheduler"])

    expression, job = engine.scheduler.crons["auth_account_purge"]
    assert expression == "0 4 * * *" and auth._purge_task is None
    await job({})
    assert await _row(engine, "users", id=alice) == []


async def test_without_the_scheduler_the_sweep_runs_on_a_loop(env):
    engine, auth = env
    alice = await _user(engine)
    await _close_at(engine, alice, datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=1))

    auth.start_account_purge([])
    for _ in range(50):  # the loop sweeps at once, then sleeps a day
        if not await _row(engine, "users", id=alice):
            break
        await asyncio.sleep(0.05)
    await auth.stop_account_purge()

    assert await _row(engine, "users", id=alice) == [] and auth._purge_task is None


async def test_a_request_bound_process_starts_no_loop(env, monkeypatch):
    # The process runs only while it handles a request: a loop there could stop mid-purge
    from kirak.core import runtime
    engine, auth = env
    monkeypatch.setattr(runtime, "_request_bound", True)

    auth.start_account_purge([])

    assert getattr(auth, "_purge_task", None) is None


async def test_destroy_on_a_soft_delete_model_is_for_the_system_only(env):
    engine, auth = env
    alice = await _user(engine)
    with user_context({"role": "admin", "user_id": alice}), pytest.raises(ValidationError):
        await engine.destroy("users", {"id": alice})
    with as_system():
        await engine.destroy("users", {"id": alice})
    assert await _row(engine, "users", id=alice) == []


# ---------------------------------------------------------------------------
# The route
# ---------------------------------------------------------------------------

async def _no_rate_limit(*_args, **_kwargs):
    return None, {}


def _app(auth):
    app = FastAPI()

    @app.exception_handler(KirakException)
    async def _handler(_request, exc):
        return JSONResponse(status_code=exc.status_code, content={"error": exc.code})

    app.include_router(get_router(auth), prefix="/auth")
    return app


async def test_the_route_closes_with_an_access_token_and_refuses_an_api_key(env):
    engine, auth = env
    alice = await _user(engine)
    raw_key, key_hash, prefix = generate_api_key()
    with as_system():
        await engine.create("auth_tokens", {
            "user_id": alice,
            "token_hash": key_hash,
            "token_type": "api_key",
            "key_prefix": prefix,
        })
    client = AsyncClient(transport=ASGITransport(app=_app(auth)), base_url="http://test")
    with patch("kirak.core.utils.crud_rate_limit.enforce_rate_limit", _no_rate_limit):
        by_key = await client.post("/auth/close-account", json={"password": PASSWORD},
                                   headers={"Authorization": f"Bearer {raw_key}"})
        assert (by_key.status_code, by_key.json()["error"]) == (401, "INVALID_TOKEN")

        token = generate_access_token({"id": alice, "email": "alice@x.io", "role": "user"})
        closed = await client.post("/auth/close-account", json={"password": PASSWORD},
                                   headers={"Authorization": f"Bearer {token}"})
    assert closed.status_code == 200 and closed.json()["data"]["user_id"] == alice
    assert (await _row(engine, "users", id=alice))[0]["closed_at"]

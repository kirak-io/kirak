# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Closing an account, against live MySQL, Postgres and SQLite: closing writes closed_at / purge_at, the
sweep's purge_at filter picks only due accounts, and the purge hard-deletes the soft-delete
users row with the auth rows.

Requires KIRAK_INTEGRATION=1 (and tests/docker-compose.yml running for MySQL / Postgres).
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet

from kirak.auth.utils.account_purge import purge_due_accounts
from kirak.cli.ddl import generate_create_table
from kirak.core.context import as_system
from kirak.core.exceptions import KirakException
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

MODELS = json.loads((Path(__file__).parents[2] / "kirak" / "auth" / "auth_models.json").read_text())


async def _sql(db, statement, params=()):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement, params)


@pytest_asyncio.fixture(params=ENGINES)
async def setup(request, tmp_path_factory, monkeypatch):
    from kirak.auth.auth import Auth
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine

    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "test-secret-key-must-be-at-least-32-bytes!!")
    monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", Fernet.generate_key().decode())
    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory, pool_max=4))
    await db.connect()
    for name, config in MODELS.items():
        await _sql(db, f"DROP TABLE IF EXISTS {name}")
        for statement in generate_create_table(name, config, request.param).split(";\n"):
            if statement.strip():
                await _sql(db, statement)

    engine = CrudEngine(models=MODELS, db_pool=db, auth=None)
    auth = Auth(kirak=engine)
    engine.auth = auth
    yield engine, auth
    for name in MODELS:
        await _sql(db, f"DROP TABLE IF EXISTS {name}")
    await db.disconnect()


async def _user(engine, email):
    with as_system():
        user_id = (await engine.create("users", {"email": email, "role": "user"}))["data"]["id"]
        await engine.create("auth_tokens", {
            "user_id": user_id,
            "token_hash": f"t{user_id}",
            "token_type": "refresh",
        })
        await engine.create("auth_social", {"provider": "github", "uid": email, "user_id": user_id})
    return user_id


async def _rows(engine, model, **filters):
    with as_system():
        return (await engine.fetch(model, {**filters}, limit=10)).get("data") or []


async def test_close_then_the_sweep_purges_only_due_accounts(setup):
    engine, auth = setup
    due, waiting = await _user(engine, "due@x.io"), await _user(engine, "waiting@x.io")
    with as_system():
        await auth.close_account({"user_id": due, "window": "24h"})
        await auth.close_account({"user_id": waiting, "window": "30d"})
    assert await _rows(engine, "auth_tokens", user_id=due) == []
    assert await purge_due_accounts(auth) == 0  # neither window is over

    past = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=1)
    with as_system():
        await engine.update("users", {"id": due}, {"purge_at": past})
    assert await purge_due_accounts(auth) == 1

    assert await _rows(engine, "users", id=due) == []
    assert await _rows(engine, "auth_social", user_id=due) == []
    assert (await _rows(engine, "users", id=waiting))[0]["closed_at"]
    assert await _rows(engine, "auth_social", user_id=waiting)


async def test_immediate_purges_in_the_call_and_restore_reopens(setup):
    engine, auth = setup
    gone, back = await _user(engine, "gone@x.io"), await _user(engine, "back@x.io")
    with as_system():
        assert (await auth.close_account({"user_id": gone, "window": "immediate"}))["data"]["purged"] is True
        await auth.close_account({"user_id": back})
        await auth.restore_account({"user_id": back})
        with pytest.raises(KirakException) as exc:
            await auth.restore_account({"user_id": back})
    assert exc.value.code == "ACCOUNT_NOT_CLOSED"
    assert await _rows(engine, "users", id=gone) == []
    user = (await _rows(engine, "users", id=back))[0]
    assert user["closed_at"] is None and user["purge_at"] is None and user["is_active"] in (True, 1)

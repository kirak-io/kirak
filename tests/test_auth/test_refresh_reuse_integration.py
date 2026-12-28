# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Against live MySQL, Postgres and SQLite: a rotated refresh token used again after
the reuse interval revokes its whole session (token family); other sessions are untouched.

Requires KIRAK_INTEGRATION=1 (and tests/docker-compose.yml running for MySQL / Postgres).
"""
from __future__ import annotations

import json
import os
from datetime import timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet

from kirak.auth.utils.datetime import get_current_utc
from kirak.auth.utils.jwt import generate_refresh_token
from kirak.auth.utils.social import create_auth_token
from kirak.cli.ddl import generate_create_table
from kirak.core.context import as_system
from kirak.core.exceptions import AuthenticationError
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

AUTH_MODELS = json.loads((Path(__file__).parents[2] / "kirak" / "auth" / "auth_models.json").read_text())
MODELS = {"users": AUTH_MODELS["users"], "auth_tokens": AUTH_MODELS["auth_tokens"]}


async def _sql(db, statement, params=()):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement, params)


@pytest_asyncio.fixture(params=ENGINES)
async def setup(request, tmp_path_factory, monkeypatch):
    """(engine, auth, db, alice) on fresh users / auth_tokens tables."""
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
    with as_system():
        alice = (await engine.create("users", {"email": "alice@x.io", "role": "user"}))["data"]["id"]
    yield engine, auth, db, alice
    for name in MODELS:
        await _sql(db, f"DROP TABLE IF EXISTS {name}")
    await db.disconnect()


async def _sign_in(engine, alice):
    """A new session (as login does): its first refresh token."""
    token = generate_refresh_token({"id": alice, "email": "alice@x.io", "role": "user"})
    await create_auth_token(engine, alice, token)
    return token


async def _age_rotations(db, seconds):
    """Move every rotated_at back, as if the rotations happened `seconds` ago."""
    ph = db.dialect.placeholder
    await _sql(db, f"UPDATE auth_tokens SET rotated_at = {ph(0)} WHERE rotated_at IS NOT NULL",
               (get_current_utc() - timedelta(seconds=seconds),))


async def _refresh(auth, token):
    return (await auth.refresh_token({"refreshToken": token}))["data"]["refreshToken"]


async def test_reuse_after_the_interval_revokes_the_session(setup, audit_events):
    engine, auth, db, alice = setup
    web = await _sign_in(engine, alice)
    phone = await _sign_in(engine, alice)

    stolen = web
    web = await _refresh(auth, web)  # the real user rotates first
    await _age_rotations(db, 60)

    with pytest.raises(AuthenticationError) as ei:
        await _refresh(auth, stolen)
    assert ei.value.code == "TOKEN_REVOKED"
    with pytest.raises(AuthenticationError):
        await _refresh(auth, web)  # the session is over for its current token too

    assert await _refresh(auth, phone)  # another session is untouched
    reused = [e for e in audit_events if e["event_type"] == "auth.refresh_reuse_detected"]
    assert [e["actor_id"] for e in reused] == [str(alice)]


async def test_reuse_when_the_thief_rotated_first(setup):
    engine, auth, db, alice = setup
    web = await _sign_in(engine, alice)
    thief = await _refresh(auth, web)
    await _age_rotations(db, 60)

    with pytest.raises(AuthenticationError):
        await _refresh(auth, web)  # the real user's copy comes back: reuse
    with pytest.raises(AuthenticationError):
        await _refresh(auth, thief)


async def test_reuse_within_the_interval_is_a_retry(setup):
    engine, auth, db, alice = setup
    web = await _sign_in(engine, alice)

    first = await _refresh(auth, web)
    second = await _refresh(auth, web)  # another tab, or a retry after a lost response
    assert first != second
    assert await _refresh(auth, first)
    assert await _refresh(auth, second)

    with as_system():
        rows = (await engine.fetch("auth_tokens", {"token_type": "refresh"}))["data"]
    assert len({row["family_id"] for row in rows}) == 1


async def test_logout_ends_the_whole_session(setup):
    engine, auth, db, alice = setup
    web = await _sign_in(engine, alice)
    phone = await _sign_in(engine, alice)
    old = web
    web = await _refresh(auth, web)

    result = await auth.logout({"token": web})
    assert result["data"]["deleted_tokens"] == 1

    for token in (old, web):
        with pytest.raises(AuthenticationError):
            await _refresh(auth, token)
    assert await _refresh(auth, phone)


async def test_logout_others_counts_sessions_not_rows(setup):
    engine, auth, db, alice = setup
    web = await _sign_in(engine, alice)
    phone = await _sign_in(engine, alice)
    phone = await _refresh(auth, phone)
    phone = await _refresh(auth, phone)  # the phone session now has 3 rows

    result = await auth.logout({"token": web, "logout_type": "others"})
    assert result["data"]["deleted_tokens"] == 1

    with pytest.raises(AuthenticationError):
        await _refresh(auth, phone)
    assert await _refresh(auth, web)

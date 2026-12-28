# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Refresh-token rotation on a database without transactions (tests/no_transaction_db.py), which has no
transactions: the old token is marked rotated first, then the new one is created. Reuse
detection works as on the other databases (test_refresh_reuse_integration.py)."""
from __future__ import annotations

import json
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
from tests import no_transaction_db

AUTH_MODELS = json.loads((Path(__file__).parents[2] / "kirak" / "auth" / "auth_models.json").read_text())
MODELS = {"users": AUTH_MODELS["users"], "auth_tokens": AUTH_MODELS["auth_tokens"]}


async def _sql(db, statement, params=()):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement, params)
            return await cur.fetchall()


@pytest_asyncio.fixture
async def setup(tmp_path, monkeypatch):
    """(engine, auth, db, alice) without transactions."""
    from kirak.auth.auth import Auth
    from kirak.core.engine import CrudEngine

    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "test-secret-key-must-be-at-least-32-bytes!!")
    monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", Fernet.generate_key().decode())
    db = no_transaction_db.driver(tmp_path / "db.sqlite")
    await db.connect()
    for name, config in MODELS.items():
        for statement in generate_create_table(name, config, "sqlite").split(";\n"):
            await _sql(db, statement)

    engine = CrudEngine(models=MODELS, db_pool=db, auth=None)
    auth = Auth(kirak=engine)
    engine.auth = auth
    with as_system():
        alice = (await engine.create("users", {"email": "alice@x.io", "role": "user"}))["data"]["id"]
    yield engine, auth, db, alice
    await db.disconnect()


async def _sign_in(engine, alice):
    token = generate_refresh_token({"id": alice, "email": "alice@x.io", "role": "user"})
    await create_auth_token(engine, alice, token)
    return token


async def _age_rotations(db, seconds):
    await _sql(db, "UPDATE auth_tokens SET rotated_at = ?1 WHERE rotated_at IS NOT NULL",
               (get_current_utc() - timedelta(seconds=seconds),))


async def _refresh(auth, token):
    return (await auth.refresh_token({"refreshToken": token}))["data"]["refreshToken"]


async def test_refresh_rotates_the_token(setup):
    engine, auth, db, alice = setup
    web = await _sign_in(engine, alice)
    new = await _refresh(auth, web)
    assert new != web
    assert await _refresh(auth, new)
    rows = await _sql(db, "SELECT rotated_at FROM auth_tokens ORDER BY id")
    assert [row["rotated_at"] is not None for row in rows] == [True, True, False]


async def test_reuse_after_the_interval_revokes_the_session(setup):
    engine, auth, db, alice = setup
    web = await _sign_in(engine, alice)
    phone = await _sign_in(engine, alice)
    stolen = web
    web = await _refresh(auth, web)
    await _age_rotations(db, 60)

    with pytest.raises(AuthenticationError) as ei:
        await _refresh(auth, stolen)
    assert ei.value.code == "TOKEN_REVOKED"
    with pytest.raises(AuthenticationError):
        await _refresh(auth, web)
    assert await _refresh(auth, phone)


async def test_reuse_within_the_interval_is_a_retry(setup):
    engine, auth, db, alice = setup
    web = await _sign_in(engine, alice)
    first = await _refresh(auth, web)
    second = await _refresh(auth, web)
    assert first != second
    assert await _refresh(auth, first)
    assert await _refresh(auth, second)


async def test_a_failed_create_leaves_a_token_the_client_can_retry(setup, monkeypatch):
    """Without a transaction the old token is already rotated when the create fails; the
    retry falls within the reuse interval, so the session survives."""
    engine, auth, db, alice = setup
    web = await _sign_in(engine, alice)
    create = engine.create

    async def failing_create(model, data, **options):
        params = {"data": data, **options}
        if model == "auth_tokens":
            raise RuntimeError("database unavailable")
        return await create(model, data, **options)

    monkeypatch.setattr(engine, "create", failing_create)
    with pytest.raises(Exception):
        await _refresh(auth, web)
    monkeypatch.setattr(engine, "create", create)

    assert await _refresh(auth, web)

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Against live MySQL, Postgres and SQLite: a key rotation re-encrypts the rows on an old
key, clears a value that no longer decrypts, leaves rows on a key missing from the keyring, and
ends when no row uses an old key.

Requires KIRAK_INTEGRATION=1 (and tests/docker-compose.yml running for MySQL / Postgres).
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet

from kirak.auth.utils import key_rotation
from kirak.cli.ddl import generate_create_table
from kirak.core import crypto
from kirak.core.context import as_system
from kirak.integrations import store
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

ROOT = Path(__file__).parents[2] / "kirak"
MODELS = {
    **json.loads((ROOT / "auth" / "auth_models.json").read_text()),
    **json.loads((ROOT / "integrations" / "integrations_models.json").read_text()),
}
OLD, NEW, GONE = b"O" * 32, b"N" * 32, b"G" * 32


def _keyring(monkeypatch, *keys: bytes) -> None:
    monkeypatch.setenv(crypto.KEYS_ENV, ",".join(base64.b64encode(key).decode() for key in keys))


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
    for name in reversed(list(MODELS)):
        await _sql(db, f"DROP TABLE IF EXISTS {name}")
    for name, config in MODELS.items():
        for statement in generate_create_table(name, config, request.param).split(";\n"):
            if statement.strip():
                await _sql(db, statement)

    engine = CrudEngine(models=MODELS, db_pool=db, auth=None)
    engine.enabled_modules = ["integrations"]
    engine.integrations = SimpleNamespace(_kirak=engine, model_name="integration_connections",
                                          run_hooks=AsyncMock())
    auth = Auth(kirak=engine)
    engine.auth = auth
    yield engine, auth
    for name in reversed(list(MODELS)):
        await _sql(db, f"DROP TABLE IF EXISTS {name}")
    await db.disconnect()


async def _create(engine, model, data):
    with as_system():
        return (await engine.create(model, data))["data"]["id"]


async def _row(engine, model, row_id):
    with as_system():
        return (await engine.fetch(model, {"id": row_id}, limit=1))["data"][0]


async def _user(engine, email):
    return await _create(engine, "users", {"email": email, "role": "user"})


async def _social(engine, user_id, uid, extra):
    token = crypto.encrypt(extra, str(user_id)) if extra else ""
    return await _create(engine, "auth_social", {"provider": "github", "uid": uid, "user_id": user_id,
                                                 "extra_data": token, "key_id": crypto.key_id_of(token)})


async def _mfa(engine, user_id, secret):
    token = crypto.encrypt({"s": secret}, str(user_id))
    return await _create(engine, "auth_mfa", {"user_id": user_id, "name": "Phone", "totp_secret": token,
                                              "confirmed_at": store.EPOCH, "last_used_step": 0,
                                              "key_id": crypto.key_id_of(token)})


async def _connection(engine, user_id, credentials):
    sealed = store.sealed(credentials, user_id, "github", "acct", {})
    return await _create(engine, "integration_connections", {
        "integration": "github", "user_id": user_id, "account_id": "acct", "status": "active",
        "connection_values": {}, "refresh_lease_until": store.EPOCH, **sealed,
    })


async def _rotate_until_done(auth):
    for _ in range(20):
        counts = await key_rotation.rotate_batch(auth, 2)
        if not counts["found"]:
            return
    raise AssertionError("the rotation did not finish")


async def test_rows_on_an_old_key_are_sealed_with_the_new_one(setup, monkeypatch):
    engine, auth = setup
    _keyring(monkeypatch, OLD)
    user_id = await _user(engine, "a@example.com")
    social_ids = [await _social(engine, user_id, f"u{i}", {"access_token": f"t{i}"}) for i in range(3)]
    mfa_id = await _mfa(engine, user_id, "SECRETBASE32")
    connection_id = await _connection(engine, user_id, {"access_token": "gh"})

    _keyring(monkeypatch, NEW, OLD)
    await _rotate_until_done(auth)

    new_id = crypto.key_id(NEW)
    for i, row_id in enumerate(social_ids):
        row = await _row(engine, "auth_social", row_id)
        assert row["key_id"] == new_id
        assert crypto.decrypt(row["extra_data"], str(user_id)) == {"access_token": f"t{i}"}
    mfa = await _row(engine, "auth_mfa", mfa_id)
    assert mfa["key_id"] == new_id and mfa["confirmed_at"]
    assert crypto.decrypt(mfa["totp_secret"], str(user_id)) == {"s": "SECRETBASE32"}
    connection = await _row(engine, "integration_connections", connection_id)
    assert connection["key_id"] == new_id and connection["version"] == 2
    assert store.read_credentials(connection) == {"access_token": "gh"}

    # The old key can now go: every row still reads.
    _keyring(monkeypatch, NEW)
    assert crypto.decrypt((await _row(engine, "auth_social", social_ids[0]))["extra_data"], str(user_id))


async def test_a_value_that_no_longer_decrypts_is_cleared(setup, monkeypatch):
    engine, auth = setup
    _keyring(monkeypatch, OLD)
    owner, other = await _user(engine, "o@example.com"), await _user(engine, "x@example.com")
    social_id = await _social(engine, owner, "u1", {"access_token": "t"})
    mfa_id = await _mfa(engine, owner, "SECRETBASE32")
    connection_id = await _connection(engine, owner, {"access_token": "gh"})
    # Values moved to another user's rows: their key is known, their AAD is not.
    for model, column, row_id in (("auth_social", "extra_data", social_id), ("auth_mfa", "totp_secret", mfa_id)):
        moved = crypto.encrypt({"s": "x"}, str(other))
        with as_system():
            await engine.update(model, {"id": row_id}, {column: moved})
    moved = store.sealed({"access_token": "x"}, other, "github", "acct", {})
    with as_system():
        await engine.update("integration_connections", {"id": connection_id}, moved)

    _keyring(monkeypatch, NEW, OLD)
    await _rotate_until_done(auth)

    social = await _row(engine, "auth_social", social_id)
    assert (social["extra_data"] or "") == "" and (social["key_id"] or "") == ""
    mfa = await _row(engine, "auth_mfa", mfa_id)
    assert (mfa["totp_secret"] or "") == "" and mfa["confirmed_at"]
    connection = await _row(engine, "integration_connections", connection_id)
    assert (connection["credentials"] or "") == "" and connection["status"] == "needs_reauth"
    assert connection["last_error"] == key_rotation.CLEARED_REASON


async def test_rows_on_a_key_missing_from_the_keyring_are_left_and_reported(setup, monkeypatch):
    engine, auth = setup
    _keyring(monkeypatch, GONE)
    user_id = await _user(engine, "g@example.com")
    social_id = await _social(engine, user_id, "u1", {"access_token": "t"})
    before = await _row(engine, "auth_social", social_id)

    _keyring(monkeypatch, NEW, OLD)
    await _rotate_until_done(auth)

    assert await _row(engine, "auth_social", social_id) == before
    assert await key_rotation.missing_key_ids(auth) == [crypto.key_id(GONE)]


async def test_a_removed_value_loses_its_old_key_id(setup, monkeypatch):
    engine, auth = setup
    _keyring(monkeypatch, OLD)
    user_id = await _user(engine, "d@example.com")
    mfa_id = await _mfa(engine, user_id, "SECRETBASE32")
    with as_system():  # what disable_mfa writes
        await engine.update("auth_mfa", {"id": mfa_id}, {"totp_secret": None})

    _keyring(monkeypatch, NEW, OLD)
    await _rotate_until_done(auth)

    assert ((await _row(engine, "auth_mfa", mfa_id))["key_id"] or "") == ""


async def test_a_run_in_this_process_ends_by_itself(setup, monkeypatch):
    engine, auth = setup
    _keyring(monkeypatch, OLD)
    user_id = await _user(engine, "p@example.com")
    social_ids = [await _social(engine, user_id, f"u{i}", {"n": i}) for i in range(5)]

    _keyring(monkeypatch, NEW, OLD)
    engine.enabled_modules = []
    assert await key_rotation.start(auth, 2, 0) == "process"
    await auth._rotation_task

    for row_id in social_ids:
        assert (await _row(engine, "auth_social", row_id))["key_id"] == crypto.key_id(NEW)

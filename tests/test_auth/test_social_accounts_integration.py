# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Against live MySQL, Postgres and SQLite: the account part of a social sign-in
(kirak/auth/social/accounts.py) on real tables, including two first sign-ins at once, which
the unique users.email and auth_social (provider, uid) resolve to one account and one link.

Requires KIRAK_INTEGRATION=1 and tests/docker-compose.yml running.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest
import pytest_asyncio

from kirak.auth.social import accounts
from kirak.core.crypto import decrypt
from kirak.auth.social.pipeline import SocialIdentity
from kirak.cli.ddl import generate_create_table
from kirak.core.context import as_system
from kirak.core.exceptions import KirakException
from tests.db_engines import ENGINES, connect_config, placeholders
from tests.test_auth.test_social_accounts import _auth

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

AUTH_MODELS = json.loads((Path(__file__).parents[2] / "kirak" / "auth" / "auth_models.json").read_text())
MODELS = {name: AUTH_MODELS[name] for name in ("users", "auth_social")}


async def _sql(db, statement, params=()):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement, params)
            return await cur.fetchall() if statement.lstrip().upper().startswith("SELECT") else None


@pytest_asyncio.fixture(params=ENGINES)
async def engine(request, tmp_path_factory, monkeypatch):
    """A Kirak engine on fresh users / auth_social tables (with their indexes)."""
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine

    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory, pool_max=4))
    await db.connect()
    for name, config in MODELS.items():
        await _sql(db, f"DROP TABLE IF EXISTS {name}")
        for statement in generate_create_table(name, config, request.param).split(";\n"):
            if statement.strip():
                await _sql(db, statement)
    yield CrudEngine(models=MODELS, db_pool=db, auth=None), db
    for name in MODELS:
        await _sql(db, f"DROP TABLE IF EXISTS {name}")
    await db.disconnect()


def _identity(verified=True):
    return SocialIdentity(provider="github", uid="gh-42", details={"email": "Ada@Example.com", "first_name": "Ada"},
                          extra_data={"access_token": "tok"}, email_verified=verified)


async def test_a_first_sign_in_creates_the_account_and_the_link(engine):
    kirak, db = engine
    user = await accounts.sign_in(_auth(kirak), _identity())
    assert (user["email"], user["role"]) == ("ada@example.com", "user")
    [link] = await _sql(db, "SELECT user_id, provider, uid, extra_data FROM auth_social")
    assert (link["user_id"], link["provider"], link["uid"]) == (user["id"], "github", "gh-42")
    assert decrypt(link["extra_data"], aad=str(user["id"])) == {"access_token": "tok"}

    again = await accounts.sign_in(_auth(kirak), _identity(verified=False))
    assert again["id"] == user["id"]


async def test_a_second_link_for_the_same_identity_is_refused(engine):
    """The unique index exists, and a duplicate insert surfaces as a KirakException."""
    kirak, _db = engine
    user = await accounts.sign_in(_auth(kirak), _identity())
    with pytest.raises(KirakException):
        with as_system():
            await kirak.create("auth_social", {
                "provider": "github",
                "uid": "gh-42",
                "user_id": user["id"],
                "extra_data": "",
            })


async def test_two_first_sign_ins_at_once_end_with_one_account_and_one_link(engine):
    kirak, db = engine
    results = await asyncio.gather(*(accounts.sign_in(_auth(kirak), _identity()) for _ in range(4)))
    assert len({user["id"] for user in results}) == 1
    assert len(await _sql(db, "SELECT id FROM users")) == 1
    assert len(await _sql(db, "SELECT id FROM auth_social")) == 1


def _no_email_identity(uid):
    return SocialIdentity(provider="reddit", uid=uid, details={"first_name": "Ada"}, allow_no_email=True)


async def test_accounts_without_an_email_store_null_and_do_not_clash(engine):
    """users.email is unique, so a second email-less account must not collide with the first."""
    kirak, db = engine
    first = await accounts.sign_in(_auth(kirak), _no_email_identity("rd-1"))
    second = await accounts.sign_in(_auth(kirak), _no_email_identity("rd-2"))
    assert first["id"] != second["id"]
    rows = await _sql(db, "SELECT email, is_verified FROM users")
    assert [(row["email"], bool(row["is_verified"])) for row in rows] == [(None, False), (None, False)]

    again = await accounts.sign_in(_auth(kirak), _no_email_identity("rd-1"))
    assert again["id"] == first["id"]


async def test_two_first_sign_ins_without_an_email_keep_one_account(engine):
    """Only the (provider, uid) link is unique here, so the losers delete the accounts they created."""
    kirak, db = engine
    results = await asyncio.gather(*(accounts.sign_in(_auth(kirak), _no_email_identity("rd-1")) for _ in range(4)))
    assert len({user["id"] for user in results}) == 1
    assert len(await _sql(db, "SELECT id FROM users")) == 1
    assert len(await _sql(db, "SELECT id FROM auth_social")) == 1

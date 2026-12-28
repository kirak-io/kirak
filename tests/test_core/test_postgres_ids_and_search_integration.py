# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Ids and search against live MySQL, Postgres and SQLite.

Regressions: a filter on the implicit `id` stayed a string and refresh-token rotation wrote the JWT
`sub` (a string) into auth_tokens.user_id; PostgreSQL refused both (500). A search by a
role with a row condition gave the search term and the condition the same numbered
placeholder; PostgreSQL failed (500).

Requires KIRAK_INTEGRATION=1 and tests/docker-compose.yml running.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet

from kirak.auth.utils.jwt import generate_refresh_token
from kirak.auth.utils.social import create_auth_token
from kirak.cli.ddl import generate_create_table
from kirak.core.context import as_system, user_context
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

AUTH_MODELS = json.loads((Path(__file__).parents[2] / "kirak" / "auth" / "auth_models.json").read_text())
_OWNER = {"role": "user", "condition": "user_id = {user_id}"}
POSTS = {
    "table": "lt214_posts",
    "schema": {"title": {"type": "string", "required": True, "searchable": True},
               "user_id": {"type": "uuid", "required": True}},
    "access": {op: [_OWNER, {"role": "admin"}] for op in ("fetch", "search", "count", "create")},
}
MODELS = {"users": AUTH_MODELS["users"], "auth_tokens": AUTH_MODELS["auth_tokens"], "lt214_posts": POSTS}


async def _sql(db, statement, params=()):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement, params)
            return await cur.fetchall() if statement.lstrip().upper().startswith("SELECT") else None


@pytest_asyncio.fixture(params=ENGINES)
async def setup(request, tmp_path_factory, monkeypatch):
    """(engine, auth, alice_id) on fresh users / auth_tokens / posts tables."""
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
        bob = (await engine.create("users", {"email": "bob@x.io", "role": "user"}))["data"]["id"]
    with user_context({"role": "admin", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0000"}):
        for owner, title in ((alice, "Kitchen tips"), (alice, "Garden"), (bob, "Kitchen secrets")):
            await engine.create("lt214_posts", {"title": title, "user_id": owner})
    yield engine, auth, alice
    for name in MODELS:
        await _sql(db, f"DROP TABLE IF EXISTS {name}")
    await db.disconnect()


async def test_fetch_by_an_id_from_the_query_string(setup):
    engine, _auth, alice = setup
    with as_system():
        result = await engine.fetch("users", {"id": str(alice)})
    assert [row["email"] for row in result["data"]] == ["alice@x.io"]


async def test_search_with_a_row_condition(setup):
    engine, _auth, alice = setup
    with user_context({"role": "user", "user_id": alice}):
        result = await engine.search("lt214_posts", "KITCHEN")
    assert [row["title"] for row in result["data"]] == ["Kitchen tips"]


async def test_refresh_token_rotation(setup):
    engine, auth, alice = setup
    user = {"id": alice, "email": "alice@x.io", "role": "user"}
    old = generate_refresh_token(user)
    await create_auth_token(engine, alice, old)

    result = await auth.refresh_token({"refreshToken": old})
    new = result["data"]["refreshToken"]
    assert result["data"]["accessToken"] and new != old

    with as_system():
        tokens = (await engine.fetch("auth_tokens", {
            "token_type": "refresh",
            "rotated_at__is_null": True,
        }))["data"]
    assert [t["user_id"] for t in tokens] == [alice]

    # Past the reuse interval the rotated token is refused (within it, it is a retry).
    auth.config.refresh_token_reuse_interval_seconds = 0
    # MySQL DATETIME rounds rotated_at to the second, so it can be up to 0.5 s ahead of now.
    await asyncio.sleep(1)
    from kirak.core.exceptions import AuthenticationError
    with pytest.raises(AuthenticationError):
        await auth.refresh_token({"refreshToken": old})

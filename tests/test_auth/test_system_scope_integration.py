# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Against live MySQL, Postgres and SQLite: the custom-route pattern the docs show
(`caller = await kirak.auth.get_current_user({"request": request})`, then Kirak calls) runs
those calls as the caller. Before, get_current_user left the request running as system, so the
route's next fetch of `users` returned every user.

Requires KIRAK_INTEGRATION=1 and tests/docker-compose.yml running.
"""
from __future__ import annotations

import json
import os
import uuid
from pathlib import Path

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

from kirak.auth.utils.jwt import generate_access_token
from kirak.cli.ddl import generate_create_table
from kirak.core.context import get_user_context, set_request_context
from tests.db_engines import ENGINES, connect_config, placeholders

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

AUTH_MODELS = json.loads((Path(__file__).parents[2] / "kirak" / "auth" / "auth_models.json").read_text())
MODELS = {name: AUTH_MODELS[name] for name in ("users", "auth_token_blacklist")}


async def _sql(db, statement, params=()):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement, params)
            return await cur.fetchall() if statement.lstrip().upper().startswith("SELECT") else None


@pytest_asyncio.fixture(params=ENGINES)
async def setup(request, tmp_path_factory, monkeypatch):
    """(client, alice_id): an app with the documented route, on fresh users / blacklist tables."""
    from kirak.auth.auth import Auth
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
    for email in ("alice@x.io", "bob@x.io"):
        await _sql(db, f"INSERT INTO users (id, email, password, role) VALUES ({ph})",
                   (str(uuid.uuid4()), email, "not-a-hash", "user"))
    alice_id = (await _sql(db, "SELECT id FROM users WHERE email = 'alice@x.io'"))[0]["id"]

    engine = CrudEngine(models=MODELS, db_pool=db, auth=None)
    auth = Auth(kirak=engine)
    engine.auth = auth  # the engine resolves HTTP callers through the auth module

    app = FastAPI()

    @app.get("/my-users")
    async def my_users(request: Request):
        # The pattern from docs/guides/common-patterns.md and crud-operations.md.
        set_request_context(request)
        caller = (await auth.get_current_user({"request": request})).get("data") or {}
        identity_after = (get_user_context() or {}).get("role")
        rows = (await engine.fetch("users", limit=10)).get("data") or []
        return {"caller": caller, "identity_after_get_current_user": identity_after,
                "emails": sorted(r["email"] for r in rows)}

    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    yield client, alice_id
    await client.aclose()
    for name in MODELS:
        await _sql(db, f"DROP TABLE IF EXISTS {name}")
    await db.disconnect()


async def test_the_documented_route_pattern_runs_as_the_caller(setup):
    client, alice_id = setup
    token = generate_access_token({"id": alice_id, "email": "alice@x.io", "role": "user"})
    body = (await client.get("/my-users", headers={"Authorization": f"Bearer {token}"})).json()
    assert body["identity_after_get_current_user"] != "system"
    assert body["emails"] == ["alice@x.io"]


async def test_get_current_user_reads_the_callers_own_row(setup):
    """/auth/me now reads the users row as the caller: the profile fields must still be there."""
    client, alice_id = setup
    token = generate_access_token({"id": alice_id, "email": "alice@x.io", "role": "user"})
    caller = (await client.get("/my-users", headers={"Authorization": f"Bearer {token}"})).json()["caller"]
    assert (caller["user_id"], caller["email"], caller["role"]) == (alice_id, "alice@x.io", "user")
    assert "is_active" in caller and "is_verified" in caller

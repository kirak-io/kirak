# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""OAuth clients, connections and their tokens on live MySQL, Postgres and SQLite.

Requires KIRAK_INTEGRATION=1 (and tests/docker-compose.yml running for MySQL / Postgres).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet

from kirak.auth.oauth_server.protocol import OAuthError, Resource
from kirak.auth.oauth_server.server import OAuthServer
from kirak.auth.utils.connected_apps import end_connected_apps
from kirak.cli.ddl import generate_create_table
from kirak.core.context import as_system
from kirak.core.exceptions import AuthenticationError
from tests.db_engines import ENGINES, connect_config
from tests.test_auth.oauth_app import CHALLENGE, REDIRECT, VERIFIER, params_of

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

AUTH_MODELS = json.loads((Path(__file__).parents[2] / "kirak" / "auth" / "auth_models.json").read_text())
MODELS = {name: AUTH_MODELS[name] for name in
          ("users", "auth_tokens", "auth_token_blacklist", "auth_oauth_clients", "auth_oauth_grants")}
ISSUER = "https://app.example.com"
SUPPORT = Resource("support", "Orders", f"{ISSUER}/mcp/support/", lambda caller: None)


async def _sql(db, statement, params=()):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement, params)


@pytest_asyncio.fixture(params=ENGINES)
async def setup(request, tmp_path_factory, monkeypatch):
    """(engine, OAuthServer, alice's id) on fresh tables."""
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
    engine.auth = Auth(kirak=engine)
    with as_system():
        alice = (await engine.create("users", {"email": "alice@x.io", "role": "user"}))["data"]["id"]
    settings = SimpleNamespace(registration="open", login_page_url="", access_token_minutes=60, refresh_token_days=30)
    yield engine, OAuthServer(engine.auth, settings, ISSUER, [SUPPORT]), alice
    for name in MODELS:
        await _sql(db, f"DROP TABLE IF EXISTS {name}")
    await db.disconnect()


async def _connect(engine, server, alice):
    """(client_id, tokens) of a new connection."""
    from kirak.auth.oauth_server import clients
    client_id = (await clients.register(engine, {"client_name": "Helper", "redirect_uris": [REDIRECT]}))["client_id"]
    page = await server.authorize({
        "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT, "code_challenge": CHALLENGE,
        "code_challenge_method": "S256", "resource": SUPPORT.url})
    answer = await server.decide(params_of(page)["oauth_request"], True, alice)
    form = {"grant_type": "authorization_code", "code": params_of(answer)["code"], "client_id": client_id,
            "redirect_uri": REDIRECT, "code_verifier": VERIFIER}
    return client_id, await server.token(form)


def _refresh(server, client_id, token):
    return server.token({"grant_type": "refresh_token", "client_id": client_id, "refresh_token": token})


async def test_connect_refresh_and_reuse(setup):
    engine, server, alice = setup
    reader = server.token_reader(SUPPORT)
    client_id, first = await _connect(engine, server, alice)
    caller = await reader.caller(first["access_token"])
    assert str(caller["user_id"]) == str(alice) and caller["oauth_client_id"] == client_id

    second = await _refresh(server, client_id, first["refresh_token"])
    await reader.caller(second["access_token"])
    await _sql(engine.db, "UPDATE auth_tokens SET rotated_at = '2020-01-01 00:00:00' WHERE rotated_at IS NOT NULL")
    with pytest.raises(OAuthError):
        await _refresh(server, client_id, first["refresh_token"])
    with pytest.raises(AuthenticationError):
        await reader.caller(second["access_token"])
    with as_system():
        assert (await engine.fetch("auth_oauth_grants", {}))["data"] == []


async def test_connections_end_one_by_one_or_together(setup):
    engine, server, alice = setup
    reader = server.token_reader(SUPPORT)
    (one, tokens_one), (_, tokens_two) = [await _connect(engine, server, alice) for _ in range(2)]
    await server.revoke({"token": tokens_one["refresh_token"], "client_id": one})
    with pytest.raises(AuthenticationError):
        await reader.caller(tokens_one["access_token"])
    await reader.caller(tokens_two["access_token"])
    await end_connected_apps(engine.auth, alice)
    with pytest.raises(AuthenticationError):
        await reader.caller(tokens_two["access_token"])


async def test_an_unused_client_is_deleted(setup):
    from kirak.auth.oauth_server import clients
    engine, server, alice = setup
    used, _ = await _connect(engine, server, alice)
    unused = (await clients.register(engine, {"redirect_uris": [REDIRECT]}))["client_id"]
    await _sql(engine.db, "UPDATE auth_oauth_clients SET created_at = '2020-01-01 00:00:00'")
    await clients.register(engine, {"redirect_uris": [REDIRECT]})
    assert (await server.clients.find(used)).name == "Helper"
    with pytest.raises(OAuthError):
        await server.clients.find(unused)

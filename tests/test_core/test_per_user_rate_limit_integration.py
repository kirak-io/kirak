# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A model's `"per": "user"` rate limit counts each signed-in user once, whatever the
credential (Bearer JWT, API key as the Bearer token, auth cookie), on live
MySQL, PostgreSQL and SQLite, and with the Redis limiter. Before, only a Bearer JWT was
recognised: API-key and cookie callers fell back to one counter per IP.

Requires KIRAK_INTEGRATION=1 and tests/docker-compose.yml; skipped otherwise.
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from kirak.auth.utils.api_key import generate_api_key
from kirak.auth.utils.jwt import generate_access_token
from kirak.cli.ddl import generate_create_table
from kirak.core.builtin_models import load_builtin_models
from kirak.core.exceptions import KirakException
from kirak.core.manifest import KirakManifest
from tests.db_engines import ENGINES, connect_config, placeholders

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

AUTH_MODELS = json.loads((Path(__file__).parents[2] / "kirak" / "auth" / "auth_models.json").read_text())
LIMIT = 2
MODELS = {
    **{name: AUTH_MODELS[name] for name in ("users", "auth_tokens")},
    "kirak_rate_limits": load_builtin_models([], {})["kirak_rate_limits"],
    "notes": {
        "table": "notes", "id_type": "integer",
        "schema": {"title": {"type": "string", "max_length": 50}},
        "access": {"fetch": [{"role": "user"}]},
        "rate_limit": {"fetch": {"max_requests": LIMIT, "window_seconds": 60, "per": "user"}},
    },
}
COOKIE = "kirak_session"
SHARED_IP = "203.0.113.7"  # every caller below comes from one office IP


async def _sql(db, statement, params=()):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement, params)
            return await cur.fetchall() if statement.lstrip().upper().startswith("SELECT") else None


@pytest_asyncio.fixture(params=[*ENGINES, "sqlite+redis"])
async def setup(request, tmp_path_factory, monkeypatch):
    """(app, credentials): the CRUD routes on fresh tables, and three users' credentials."""
    from kirak.auth.auth import Auth
    from kirak.core.crud_router import get_router
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine

    engine_name = request.param.split("+")[0]
    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    if request.param.endswith("+redis"):
        import fakeredis
        redis = fakeredis.FakeAsyncRedis(decode_responses=True)
        monkeypatch.setenv("KIRAK_REDIS_URL", "redis://fake")
        monkeypatch.setattr("kirak.core.utils.redis_rate_limit.get_redis_client", AsyncMock(return_value=redis))
        monkeypatch.setattr("kirak.core.utils.redis_client.get_redis_client", AsyncMock(return_value=redis))
        # Bound by name at import: each needs its own patch, or it opens a real client to redis://fake.
        monkeypatch.setattr("kirak.auth.utils.redis_client.get_redis_client", AsyncMock(return_value=redis))
        monkeypatch.setattr("kirak.auth.utils.token_revocation.get_redis_client", AsyncMock(return_value=redis))
    monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", Fernet.generate_key().decode())

    db = create_database_driver(engine_name, connect_config(engine_name, tmp_path_factory, pool_max=6))
    await db.connect()
    for name, config in MODELS.items():
        await _sql(db, f"DROP TABLE IF EXISTS {name}")
        for statement in generate_create_table(name, config, engine_name).split(";\n"):
            await _sql(db, statement)
    ph4, ph5 = placeholders(engine_name, 4), placeholders(engine_name, 5)
    users = {}
    for name in ("alice", "bob", "carol"):
        await _sql(db, f"INSERT INTO users (id, email, password, role) VALUES ({ph4})",
                   (str(uuid.uuid4()), f"{name}@x.io", "x", "user"))
        users[name] = (await _sql(db, f"SELECT id FROM users WHERE email = '{name}@x.io'"))[0]["id"]
    keys = {}
    for name in ("alice", "bob"):
        raw, key_hash, prefix = generate_api_key()
        expires = (datetime.now(timezone.utc) + timedelta(days=1)).replace(tzinfo=None)
        await _sql(db, f"INSERT INTO auth_tokens (id, user_id, token_hash, token_type, expires_at) VALUES ({ph5})",
                   (str(uuid.uuid4()), users[name], key_hash, "api_key", expires))
        keys[name] = raw

    engine = CrudEngine(models=MODELS, db_pool=db, auth=None, manifest=KirakManifest())
    auth = Auth(kirak=engine)
    auth.config.cookie_name = COOKIE
    engine.auth = auth
    app = FastAPI()

    @app.exception_handler(KirakException)
    async def _handler(request, exc):
        return JSONResponse(status_code=exc.status_code, content={
            "statusCode": exc.status_code, "status": "error", "error": exc.code, "message": exc.message, "data": None})

    app.include_router(get_router(engine))

    def jwt(name):
        return generate_access_token({"id": users[name], "email": f"{name}@x.io", "role": "user"})

    credentials = {
        "alice-key": {"Authorization": f"Bearer {keys['alice']}"},
        "alice-jwt": {"Authorization": f"Bearer {jwt('alice')}"},
        "bob-key": {"Authorization": f"Bearer {keys['bob']}"},
        "carol-cookie": {"Cookie": f"{COOKIE}={jwt('carol')}"},
        "bad-key": {"Authorization": f"Bearer {generate_api_key()[0]}"},
    }
    yield app, credentials
    for name in MODELS:
        await _sql(db, f"DROP TABLE IF EXISTS {name}")
    await db.disconnect()


async def _fetch(app, headers):
    transport = ASGITransport(app=app, client=(SHARED_IP, 50000))
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return (await client.get("/notes/fetch", headers=headers)).status_code


async def _statuses(app, headers, count):
    return [await _fetch(app, headers) for _ in range(count)]


async def test_api_key_users_behind_one_ip_have_their_own_limit(setup):
    app, creds = setup
    assert await _statuses(app, creds["alice-key"], LIMIT + 1) == [200, 200, 429]
    assert await _statuses(app, creds["bob-key"], LIMIT) == [200, 200]  # was 429: Alice's IP counter


async def test_a_cookie_caller_has_their_own_limit(setup):
    app, creds = setup
    await _statuses(app, creds["alice-key"], LIMIT)
    assert await _statuses(app, creds["carol-cookie"], LIMIT + 1) == [200, 200, 429]


async def test_one_user_shares_one_counter_across_credentials(setup):
    app, creds = setup
    assert await _fetch(app, creds["alice-jwt"]) == 200
    assert await _fetch(app, creds["alice-key"]) == 200
    assert await _fetch(app, creds["alice-jwt"]) == 429


async def test_a_bad_key_is_counted_per_ip_and_still_refused(setup):
    app, creds = setup
    assert await _statuses(app, creds["bad-key"], LIMIT + 1) == [401, 401, 429]
    assert await _statuses(app, {}, 1) == [429]  # a guest from the same IP shares that counter


async def test_the_api_key_is_looked_up_once_per_request(setup, monkeypatch):
    import kirak.auth.operations.get_current_user as gcu

    app, creds = setup
    lookups = []
    real = gcu._get_current_user_by_api_key

    async def counting(auth, raw_key):
        lookups.append(raw_key)
        return await real(auth, raw_key)

    monkeypatch.setattr(gcu, "_get_current_user_by_api_key", counting)
    assert await _fetch(app, creds["bob-key"]) == 200
    assert len(lookups) == 1

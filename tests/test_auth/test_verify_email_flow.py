# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The verification link opens a page that changes nothing; POST /auth/verify-email verifies and runs
the verify_email hooks; auth.verify_email_page_url points the link at the app. Real routes on SQLite."""
import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest_asyncio
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from kirak.auth.auth import Auth
from kirak.auth.router import get_router
from kirak.core.context import as_system
from kirak.core.error_response import create_error_response
from kirak.core.exceptions import KirakException, PermissionDenied
from kirak.core.manifest import KirakManifest
from tests.db_engines import sqlite_engine

AUTH_MODELS = json.loads((Path(__file__).parents[2] / "kirak" / "auth" / "auth_models.json").read_text())


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr("kirak.core.utils.crud_rate_limit.enforce_rate_limit", _no_limit)
    engine = await sqlite_engine(tmp_path / "kirak.db", AUTH_MODELS)
    engine.manifest = KirakManifest()
    engine.manifest.base_url = "https://api.example.com"
    auth = Auth(kirak=engine)
    engine.auth = auth
    app = FastAPI()

    @app.exception_handler(KirakException)
    async def _handler(_request, exc):
        return JSONResponse(status_code=exc.status_code, content=create_error_response(exc))

    app.include_router(get_router(auth), prefix="/auth")
    with as_system():
        user_id = (await engine.create("users", {
            "email": "alice@x.io",
            "role": "user",
            "is_verified": False,
        }))["data"]["id"]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as client:
        yield engine, auth, client, user_id
    await engine.db.disconnect()


async def _no_limit(*_args, **_kwargs):
    return None, {}


async def _link(auth, user_id):
    result = await auth.generate_verification_link({"user_id": user_id, "email": "alice@x.io",
                                                    "type": "email_verification"})
    return result["data"]["secure_link"]


async def _verified(engine, user_id):
    with as_system():
        return bool((await engine.fetch("users", {"id": user_id}, limit=1))["data"][0]["is_verified"])


async def test_opening_the_link_verifies_nothing(env):
    engine, auth, client, user_id = env
    link = urlparse(await _link(auth, user_id))
    assert link.path == "/auth/verify-email"
    page = await client.get(f"{link.path}?{link.query}")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert "Verify my email" in page.text and "/auth" in page.text
    assert not await _verified(engine, user_id)


async def test_the_post_verifies_and_runs_the_hooks(env):
    engine, auth, client, user_id = env
    calls = []
    auth.hook("before_verify_email")(lambda payload: calls.append(("before", sorted(payload))))
    auth.hook("after_verify_email")(lambda result: calls.append(("after", result["data"])))
    token = parse_qs(urlparse(await _link(auth, user_id)).query)["token"][0]
    response = await client.post("/auth/verify-email", json={"token": token})
    assert response.status_code == 200, response.text
    assert await _verified(engine, user_id)
    assert calls == [("before", ["token"]),
                     ("after", {"user_id": user_id, "email": "alice@x.io", "is_verified": True})]
    again = await client.post("/auth/verify-email", json={"token": token})
    assert again.status_code == 409 and again.json()["error"] == "EMAIL_ALREADY_VERIFIED"


async def test_a_sync_before_hook_refuses(env):
    engine, auth, client, user_id = env

    def not_yet(payload):
        raise PermissionDenied("Not now")

    auth.hook("before_verify_email")(not_yet)
    token = parse_qs(urlparse(await _link(auth, user_id)).query)["token"][0]
    response = await client.post("/auth/verify-email", json={"token": token})
    assert response.status_code == 403
    assert not await _verified(engine, user_id)


async def test_a_bad_token_is_400(env):
    _, _, client, _ = env
    response = await client.post("/auth/verify-email", json={"token": "nope"})
    assert response.status_code == 400 and response.json()["error"] == "INVALID_VERIFICATION_TOKEN"


async def test_the_page_url_setting_points_the_link_at_the_app(env):
    engine, auth, _, user_id = env
    engine.manifest.auth.verify_email_page_url = "https://app.example.com/verify"
    assert (await _link(auth, user_id)).startswith("https://app.example.com/verify?token=")

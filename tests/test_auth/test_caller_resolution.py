# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Every module's routes accept the same credentials and answer the same way.

One matrix over real HTTP: a Bearer JWT, an API key as the Bearer token and the auth cookie
each reach a signed-in route of AI, scheduler, storage, notifications and
/admin; no credential is 401 MISSING_TOKEN; a user on an admin route is 403 PERMISSION_DENIED.
JWTs are real; the API-key database lookup is mocked.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from kirak.auth.utils.api_key import generate_api_key
from kirak.auth.utils.jwt import generate_access_token
from kirak.kirak_instance import create_app

COOKIE = "kirak_token"
OK = {"statusCode": 200, "status": "success", "message": "ok", "data": {}}
API_KEY_USER = generate_api_key()[0]
API_KEY_ADMIN = generate_api_key()[0]


def _auth():
    """What get_auth_dependency reads from the auth module."""
    return SimpleNamespace(logger=MagicMock(), kirak=None, config=SimpleNamespace(cookie_name=COOKIE))


def _app(monkeypatch):
    from kirak.ai.agent_definition import AgentDefinition
    from kirak.ai.router import get_router as ai_router
    from kirak.core.admin_router import get_router as admin_router
    from kirak.notifications.router import get_router as notifications_router
    from kirak.scheduler.scheduler import SchedulerModule
    from kirak.storage.router import get_router as storage_router

    users = {API_KEY_USER: {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "email": "u@x", "role": "user", "token": None, "status_code": 200},
             API_KEY_ADMIN: {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "email": "a@x", "role": "admin", "token": None, "status_code": 200}}

    async def api_key_lookup(auth, raw_key):
        return users.get(raw_key)
    monkeypatch.setattr("kirak.auth.operations.get_current_user._get_current_user_by_api_key", api_key_lookup)
    auth = _auth()

    ai = MagicMock(auth=auth)
    ai.agent_definitions.return_value = {
        name: AgentDefinition(name=name, description="", model="test", instructions="",
                              tools=[], input_schema={}, output_schema=None, access=access)
        for name, access in (("users_agent", "User"), ("admins_agent", "Admin"), ("public_agent", "Guest"))
    }
    ai.prompt = AsyncMock(return_value=OK)
    ai.run_agent = AsyncMock(return_value=OK)
    storage = MagicMock(auth=auth)
    storage.list = AsyncMock(return_value=OK)
    notifications = MagicMock(auth=auth, kirak=None)
    notifications.inbox.fetch_unread = AsyncMock(return_value=OK)
    notifications.send_email = AsyncMock(return_value=OK)
    kirak = MagicMock()
    kirak.fetch = AsyncMock(return_value={"data": []})
    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)

    app = create_app(title="t")
    app.include_router(ai_router(ai), prefix="/ai")
    app.include_router(SchedulerModule(auth=auth).router(), prefix="/scheduler")
    app.include_router(storage_router(storage), prefix="/storage")
    app.include_router(notifications_router(notifications), prefix="/notifications")
    app.include_router(admin_router(auth, kirak), prefix="/admin")
    return TestClient(app, raise_server_exceptions=False), ai


SIGNED_IN = [  # (method, path, body) any signed-in caller may use
    ("POST", "/ai/prompt", {"prompt": "hi"}),
    ("POST", "/ai/agents/users_agent/run", {"prompt": "hi"}),
    ("GET", "/storage/list", None),
    ("GET", "/notifications/inbox/unread?user_id=0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", None),
]
ADMIN_ONLY = [
    ("POST", "/ai/agents/admins_agent/run", {"prompt": "hi"}),
    ("GET", "/scheduler/registered", None),
    ("POST", "/notifications/send-email", {"to": "a@b.c"}),
    ("GET", "/admin/rate-limits", None),
]


def _credentials(role):
    """Every credential form Kirak accepts, for a user (id "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007") or an admin (id "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001")."""
    user_id, key = ("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", API_KEY_USER) if role == "user" else ("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", API_KEY_ADMIN)
    jwt = generate_access_token({"id": user_id, "email": f"{role}@x", "role": role})
    return {
        "bearer_jwt": ({"Authorization": f"Bearer {jwt}"}, {}),
        "bearer_api_key": ({"Authorization": f"Bearer {key}"}, {}),
        "cookie": ({}, {COOKIE: jwt}),
    }


def _call(client, method, path, body, headers=None, cookies=None):
    client.cookies.clear()
    for name, value in (cookies or {}).items():
        client.cookies.set(name, value)
    return client.request(method, path, json=body, headers=headers or {})


@pytest.mark.stub_answers  # the modules answer a stand-in {} (it checks credentials, not answers)
@pytest.mark.parametrize("form", ["bearer_jwt", "bearer_api_key", "cookie"])
@pytest.mark.parametrize("method,path,body", SIGNED_IN)
def test_every_credential_reaches_signed_in_routes(monkeypatch, form, method, path, body):
    client, _ = _app(monkeypatch)
    headers, cookies = _credentials("user")[form]
    assert _call(client, method, path, body, headers, cookies).status_code == 200


@pytest.mark.parametrize("form", ["bearer_jwt", "bearer_api_key", "cookie"])
@pytest.mark.parametrize("method,path,body", ADMIN_ONLY)
def test_every_credential_reaches_admin_routes_as_admin(monkeypatch, form, method, path, body):
    client, _ = _app(monkeypatch)
    headers, cookies = _credentials("admin")[form]
    assert _call(client, method, path, body, headers, cookies).status_code == 200


@pytest.mark.parametrize("method,path,body", SIGNED_IN + ADMIN_ONLY)
def test_no_credential_is_401(monkeypatch, method, path, body):
    client, _ = _app(monkeypatch)
    response = _call(client, method, path, body)
    assert (response.status_code, response.json()["error"]) == (401, "MISSING_TOKEN")


@pytest.mark.parametrize("method,path,body", ADMIN_ONLY)
def test_a_user_on_an_admin_route_is_403(monkeypatch, method, path, body):
    client, _ = _app(monkeypatch)
    headers, _ = _credentials("user")["bearer_jwt"]
    response = _call(client, method, path, body, headers)
    assert (response.status_code, response.json()["error"]) == (403, "PERMISSION_DENIED")


@pytest.mark.parametrize("method,path,body", SIGNED_IN)
def test_an_api_key_in_x_api_key_is_not_read(monkeypatch, method, path, body):
    client, _ = _app(monkeypatch)
    response = _call(client, method, path, body, {"X-API-Key": API_KEY_USER})
    assert (response.status_code, response.json()["error"]) == (401, "MISSING_TOKEN")


def test_an_invalid_token_is_401_not_guest(monkeypatch):
    client, _ = _app(monkeypatch)
    response = _call(client, "POST", "/ai/agents/public_agent/run", {"prompt": "hi"},
                     {"Authorization": "Bearer not-a-jwt"})
    assert (response.status_code, response.json()["error"]) == (401, "INVALID_TOKEN")


def test_a_guest_agent_takes_guests_and_signed_in_callers(monkeypatch):
    client, _ = _app(monkeypatch)
    assert _call(client, "POST", "/ai/agents/public_agent/run", {"prompt": "hi"}).status_code == 200
    headers, _ = _credentials("user")["bearer_jwt"]
    assert _call(client, "POST", "/ai/agents/public_agent/run", {"prompt": "hi"}, headers).status_code == 200


@pytest.mark.parametrize("form", ["bearer_jwt", "bearer_api_key"])
def test_streaming_gets_the_flat_caller(monkeypatch, form):
    """The stream's conversation owner comes from this caller: it must be the user."""
    seen = {}

    async def fake_stream(ai, params, current_user=None):
        seen.update(current_user)
        yield "data: {}\n\n"
    monkeypatch.setattr("kirak.ai.router._run_agent_stream", fake_stream)
    client, _ = _app(monkeypatch)
    headers, _ = _credentials("user")[form]
    assert _call(client, "POST", "/ai/agents/users_agent/run", {"prompt": "hi", "stream": True}, headers).status_code == 200
    assert (seen["role"], seen["user_id"]) == ("user", "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007")

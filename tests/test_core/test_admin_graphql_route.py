# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""GET /admin/models and POST /admin/graphql: only an admin API key with admin:models scopes
gets past, every other caller gets 404; a scoped key is refused on every other route."""
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from kirak.auth.utils.api_key import generate_api_key
from kirak.core.admin_router import get_router
from kirak.core.exceptions import KirakException

PACKAGE = Path(__file__).parents[2] / "kirak"
_AUTH = json.loads((PACKAGE / "auth" / "auth_models.json").read_text())
_PAYMENTS = json.loads((PACKAGE / "payments" / "payments_models.json").read_text())
MODELS = {
    "users": _AUTH["users"],
    "auth_tokens": _AUTH["auth_tokens"],
    "transactions": _PAYMENTS["transactions"],
    "orders": {"table": "orders", "schema": {"total": {"type": "integer"}}, "access": {"fetch": [{"role": "*"}]}},
}
ADMIN_ID = "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0003"
KEY = generate_api_key()[0]
QUERY = {"query": "{ transactions(limit: 5) { id } }"}


def _caller(role="admin", scopes=None):
    return {"user_id": ADMIN_ID, "id": ADMIN_ID, "role": role, "api_key_scopes": scopes or [],
            "token": None, "status_code": 200}


@pytest.fixture
def kirak():
    mock = MagicMock()
    mock._crud_engine.models = MODELS
    mock.graphql = AsyncMock(return_value={"statusCode": 200, "data": {"transactions": [{"id": 1}, {"id": 2}]}})
    mock.fetch = AsyncMock(return_value={"data": []})
    return mock


@pytest.fixture(autouse=True)
def _no_rate_limit(monkeypatch):
    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    monkeypatch.setattr("kirak.core.utils.crud_rate_limit.check_rate_limit", AsyncMock(return_value=(None, {})))


def _app(kirak):
    app = FastAPI()

    @app.exception_handler(KirakException)
    async def _handler(request, exc):
        return JSONResponse(status_code=exc.status_code, content={"error": exc.code, "message": exc.message})

    app.include_router(get_router(MagicMock(), kirak), prefix="/admin")
    return app


async def _call(kirak, caller, method="POST", path="/admin/graphql", body=QUERY, bearer=KEY):
    """The request, with the API key lookup answering `caller`: the real auth dependency and
    scope check run."""
    lookup = AsyncMock(return_value=caller)
    headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
    with patch("kirak.auth.operations.get_current_user._get_current_user_by_api_key", lookup):
        async with AsyncClient(transport=ASGITransport(app=_app(kirak)), base_url="http://t") as client:
            if method == "GET":
                return await client.get(path, headers=headers)
            return await client.post(path, json=body, headers=headers)


async def test_a_scoped_admin_key_reads_its_models(kirak):
    with patch("kirak.monitoring.audit.emit_audit_event") as audit:
        response = await _call(kirak, _caller(scopes=["admin:models:transactions"]))
    assert response.status_code == 200
    assert response.json()["data"]["transactions"] == [{"id": 1}, {"id": 2}]
    sent = kirak.graphql.call_args[0][0]
    assert sent["admin_models"] == ["transactions"] and sent["query"] == QUERY["query"]
    event, kwargs = audit.call_args[0][0], audit.call_args[1]
    assert event == "admin.models.read"
    assert kwargs["metadata"] == {"models": ["transactions"], "rows": {"transactions": 2}}


async def test_the_bare_scope_opens_every_admin_readable_internal_model(kirak):
    await _call(kirak, _caller(scopes=["admin:models"]))
    assert kirak.graphql.call_args[0][0]["admin_models"] == ["users", "transactions"]


@pytest.mark.parametrize("caller", [
    _caller(),                                            # an admin key without scopes
    _caller(role="user", scopes=["admin:models"]),        # a user's key, even with the scope
    _caller(scopes=["mcp:support"]),                      # another scope -> refused, see below
], ids=["unscoped-admin", "scoped-user", "mcp-scope"])
async def test_other_keys_get_nothing(kirak, caller):
    response = await _call(kirak, caller)
    assert response.status_code in (403, 404)
    kirak.graphql.assert_not_called()


async def test_an_unscoped_admin_key_gets_404(kirak):
    assert (await _call(kirak, _caller())).status_code == 404


async def test_a_signed_in_admin_without_a_key_gets_404(kirak, monkeypatch):
    async def resolve(auth, request):
        return {"user_id": ADMIN_ID, "role": "admin"}          # a JWT or the cookie: no key scopes
    monkeypatch.setattr("kirak.auth.operations.get_current_user.resolve_caller", resolve)
    assert (await _call(kirak, None, bearer=None)).status_code == 404
    assert (await _call(kirak, None, method="GET", path="/admin/models", bearer=None)).status_code == 404


async def test_a_guest_gets_404(kirak):
    assert (await _call(kirak, None, bearer=None)).status_code == 404


async def test_a_scoped_key_is_refused_on_other_admin_routes(kirak):
    response = await _call(kirak, _caller(scopes=["admin:models"]), method="GET", path="/admin/rate-limits")
    assert response.status_code == 403
    assert "admin data routes" in response.json()["message"]


async def test_the_models_listing(kirak):
    response = await _call(kirak, _caller(scopes=["admin:models:users", "admin:models:auth_tokens"]),
                           method="GET", path="/admin/models")
    assert response.status_code == 200
    [users] = response.json()["data"]
    assert users["name"] == "users"
    assert set(users["operations"]) == {"fetch", "search"}
    fields = {f["name"]: f for f in users["fields"]}
    assert fields["password"]["readable"] is False
    assert fields["email"]["readable"] is True and fields["email"]["searchable"] is True
    assert fields["created_at"]["readable"] is True


async def test_a_body_without_a_query_is_refused(kirak):
    response = await _call(kirak, _caller(scopes=["admin:models"]), body={"variables": {}})
    assert response.status_code == 400
    kirak.graphql.assert_not_called()

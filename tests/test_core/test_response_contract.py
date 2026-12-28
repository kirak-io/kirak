# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""End-to-end response-contract guard.

Drives the real FastAPI app (create_app + crud_router) with a stub kirak
and asserts that every failure renders the canonical error envelope with
HTTP status == statusCode, and that success bodies carry no 'token' key.
"""
import pytest
from fastapi.testclient import TestClient

from kirak.core.crud_router import get_router
from kirak.kirak_instance import create_app
from kirak.core.exceptions import AuthenticationError, PermissionDenied, ValidationError


class _StubKirak:
    def __init__(self, fetch_impl):
        self.models = {"widgets": {}}
        self.db = None
        self._fetch_impl = fetch_impl

    async def dispatch(self, model, operation, params):
        return await self._fetch_impl(model, params)

    async def graphql(self, params):
        return await self._fetch_impl("graphql", params)


def _client(fetch_impl):
    app = create_app(title="t")
    app.include_router(get_router(_StubKirak(fetch_impl)))
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.asyncio
async def test_invalid_api_key_on_fetch_is_401_with_envelope():
    async def impl(model, params):
        raise AuthenticationError("Invalid or expired API key", code="INVALID_API_KEY")
    r = _client(impl).get("/widgets/fetch")
    assert r.status_code == 401
    b = r.json()
    assert b["statusCode"] == 401
    assert b["status"] == "error"
    assert b["error"] == "INVALID_API_KEY"


@pytest.mark.asyncio
async def test_success_envelope_has_no_token():
    async def impl(model, params):
        return {"statusCode": 200, "status": "success", "message": "ok", "data": [], "pagination": None}
    r = _client(impl).get("/widgets/fetch")
    assert r.status_code == 200
    assert "token" not in r.json()


@pytest.mark.asyncio
async def test_permission_denied_on_graphql_is_403():
    async def impl(model, params):
        raise PermissionDenied("Access denied for 'secrets'")
    r = _client(impl).post("/graphql", json={"query": "{ secrets { id } }"})
    assert r.status_code == 403
    assert r.json()["error"] == "PERMISSION_DENIED"


@pytest.mark.asyncio
async def test_no_credentials_on_public_model_is_200():
    async def impl(model, params):
        return {"statusCode": 200, "status": "success", "message": "ok", "data": [], "pagination": None}
    r = _client(impl).get("/widgets/fetch")
    assert r.status_code == 200
    assert r.json()["status"] == "success"


@pytest.mark.asyncio
async def test_bulk_all_failed_is_400():
    async def impl(model, params):
        raise ValidationError("No valid records to insert",
                              details={"failed_records": [{"record": {}, "error": "bad"}]})
    r = _client(impl).post("/widgets/create", json={"data": [{}]})
    assert r.status_code == 400
    b = r.json()
    assert b["statusCode"] == 400
    assert b["status"] == "error"
    assert b["error"] == "VALIDATION_ERROR"
    assert b["details"]["failed_records"]

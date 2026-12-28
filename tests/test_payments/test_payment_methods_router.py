# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The /payments/methods routes over a real Payments module."""
from contextlib import contextmanager
from unittest.mock import patch

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from kirak.core.error_response import create_error_response, create_success_response
from kirak.core.exceptions import KirakException
from kirak.payments.payments import Payments
from kirak.payments.providers.capabilities import SupportsPaymentMethods
from kirak.payments.router import get_router
from kirak.payments.utils import method_store


class _Provider(SupportsPaymentMethods):
    TYPE_NAME = "fake"

    def __init__(self):
        self.calls = []

    async def start_payment_method_setup(self, params):
        self.calls.append(("setup", params))
        return create_success_response(data={"url": "https://pay.example/setup"})

    async def detach_payment_method(self, params):
        self.calls.append(("detach", params))
        return create_success_response(data={})

    async def set_default_payment_method(self, params):
        self.calls.append(("default", params))
        return create_success_response(data={})


def _client(fake_crud):
    module = Payments()
    module._kirak = fake_crud
    provider = _Provider()
    module._get_provider = lambda name=None: provider
    app = FastAPI()

    @app.exception_handler(KirakException)
    async def _handler(request: Request, exc: KirakException):
        return JSONResponse(status_code=exc.status_code, content=create_error_response(exc))

    app.include_router(get_router(module), prefix="/payments")
    return TestClient(app), provider


@contextmanager
def _identity(role, user_id):
    identity = {"role": role, "token": None, "status_code": 200, "user_id": user_id}

    def fake_get_auth_dependency(auth):
        async def dependency(model_name=None, request_or_payload=None):
            return identity
        return dependency

    with patch("kirak.auth.operations.get_current_user.get_auth_dependency", fake_get_auth_dependency):
        yield


class TestMethodRoutes:
    def test_setup_needs_credentials(self, fake_crud):
        client, provider = _client(fake_crud)
        response = client.post("/payments/methods/setup", json={"user_id": "42", "consent": {"text_version": "v1"}})
        assert response.status_code == 401
        assert provider.calls == []

    def test_setup_returns_url(self, fake_crud):
        client, provider = _client(fake_crud)
        with _identity("user", "42"):
            response = client.post("/payments/methods/setup", json={"user_id": "42", "consent": {"text_version": "v1"}})
        assert response.status_code == 200
        assert response.json()["data"]["url"] == "https://pay.example/setup"
        assert provider.calls[0][1]["consent"]["ip"]

    async def test_list_and_detach(self, fake_crud):
        row, _ = await method_store.save_method(fake_crud, "main", 42, "pm_1")
        client, provider = _client(fake_crud)
        with _identity("user", "42"):
            listed = client.get("/payments/methods", params={"user_id": "42"})
            removed = client.delete(f"/payments/methods/{row['id']}")
        assert [m["id"] for m in listed.json()["data"]["payment_methods"]] == [row["id"]]
        assert removed.json()["data"]["status"] == "revoked"

    async def test_default_for_someone_else_is_403(self, fake_crud):
        row, _ = await method_store.save_method(fake_crud, "main", 42, "pm_1")
        client, provider = _client(fake_crud)
        with _identity("user", "7"):
            response = client.post(f"/payments/methods/{row['id']}/default")
        assert response.status_code == 403
        assert provider.calls == []

    def test_there_is_no_charge_route(self, fake_crud):
        client, _ = _client(fake_crud)
        with _identity("admin", "1"):
            response = client.post("/payments/methods/charge", json={})
        assert response.status_code in (404, 405)

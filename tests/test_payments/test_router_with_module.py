"""The real router over a real Payments module: authorization comes from the operations."""
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from kirak.core.error_response import create_error_response, create_success_response
from kirak.core.exceptions import KirakException
from kirak.payments.payments import Payments
from kirak.payments.router import get_router

# Its stand-in providers answer with placeholder data: these tests are about the dispatch, not the answer
pytestmark = pytest.mark.stub_answers

PAYMENT = {"user_id": "42", "amount": 1000, "currency": "USD", "name": "Pro", "type": "one_time"}


class _Provider:
    WEBHOOK_SIGNATURE_HEADER = "x-sig"
    EVENT_MAP = {}

    def __init__(self):
        self.calls = []

    async def initiate_payment(self, params):
        self.calls.append(dict(params))
        return create_success_response(data={"url": "https://pay.example/1"})

    async def handle_webhook(self, params):
        self.calls.append(dict(params))
        return create_success_response(data={"event_type": "x"})


def _client():
    module = Payments()
    provider = _Provider()
    module._get_provider = lambda name=None: provider
    app = FastAPI()

    @app.exception_handler(KirakException)
    async def _handler(request: Request, exc: KirakException):
        return JSONResponse(status_code=exc.status_code, content=create_error_response(exc))

    app.include_router(get_router(module), prefix="/payments")
    return TestClient(app), provider


@contextmanager
def _identity(role, user_id=None):
    identity = {"role": role, "token": None, "status_code": 200}
    if user_id is not None:
        identity["user_id"] = user_id

    def fake_get_auth_dependency(auth):
        async def dependency(model_name=None, request_or_payload=None):
            return identity
        return dependency

    with patch("kirak.auth.operations.get_current_user.get_auth_dependency", fake_get_auth_dependency):
        yield


class TestAuthorizationThroughTheOperations:
    def test_no_credentials_is_401_with_the_canonical_envelope(self):
        client, provider = _client()
        response = client.post("/payments/initiate", json=PAYMENT)
        assert response.status_code == 401
        assert response.json()["error"] == "AUTHENTICATION_ERROR"
        assert provider.calls == []

    def test_own_user_id_succeeds(self):
        client, provider = _client()
        with _identity("user", "42"):
            response = client.post("/payments/initiate", json=PAYMENT)
        assert response.status_code == 200
        assert len(provider.calls) == 1

    def test_someone_elses_user_id_is_403(self):
        client, provider = _client()
        with _identity("user", "42"):
            response = client.post("/payments/initiate", json=dict(PAYMENT, user_id="99"))
        assert response.status_code == 403
        assert response.json()["error"] == "PERMISSION_DENIED"
        assert provider.calls == []

    def test_admin_may_act_for_another_user(self):
        client, provider = _client()
        with _identity("admin", "1"):
            response = client.post("/payments/initiate", json=dict(PAYMENT, user_id="99"))
        assert response.status_code == 200

    def test_the_webhook_route_needs_no_credentials(self):
        client, provider = _client()
        response = client.post("/payments/webhook/any", content=b"{}", headers={"x-sig": "s"})
        assert response.status_code == 200
        assert provider.calls[0]["signature"] == "s"

"""Webhook params include query string from the request."""
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from kirak.core.error_response import create_error_response, create_success_response
from kirak.core.exceptions import KirakException
from kirak.payments.payments import Payments
from kirak.payments.router import get_router


class _Provider:
    WEBHOOK_SIGNATURE_HEADER = "x-sig"
    EVENT_MAP = {}

    def __init__(self):
        self.calls = []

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


class TestWebhookParams:
    def test_query_params_included_in_webhook_params(self):
        """Query string from webhook request should be included in params."""
        client, provider = _client()
        response = client.post(
            "/payments/webhook/default?data.id=ABC&type=payment",
            content=b"{}",
            headers={"x-sig": "sig-value"}
        )
        assert response.status_code == 200
        assert len(provider.calls) == 1

        webhook_params = provider.calls[0]
        assert "query" in webhook_params
        assert webhook_params["query"] == {"data.id": "ABC", "type": "payment"}

    def test_query_params_empty_when_no_query_string(self):
        """Query dict should be empty when no query string present."""
        client, provider = _client()
        response = client.post(
            "/payments/webhook/default",
            content=b"{}",
            headers={"x-sig": "sig-value"}
        )
        assert response.status_code == 200
        assert len(provider.calls) == 1

        webhook_params = provider.calls[0]
        assert "query" in webhook_params
        assert webhook_params["query"] == {}

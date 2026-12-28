"""Tests for kirak/payments/router.py -- routing and delegation. Authorization is tested
in test_operation_auth.py and test_router_with_module.py."""
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from kirak.core.context import get_request_context
from kirak.core.error_response import create_error_response
from kirak.core.exceptions import KirakException
from kirak.payments.router import get_router


class _FakeProvider:
    def __init__(self, signature_header):
        self.WEBHOOK_SIGNATURE_HEADER = signature_header


class _FakePayments:
    """Stand-in for the Payments module -- records what the router delegates to it."""

    _PROVIDERS = {
        "stripe": _FakeProvider("stripe-signature"),
        "acmepay": _FakeProvider("x-acme-signature"),
    }

    def __init__(self):
        self.webhook_calls = []
        self.initiate_calls = []
        self.request_seen = []
        self.connect_calls = []

    def _get_provider(self, name):
        if name not in self._PROVIDERS:
            raise KirakException(
                f"payments provider '{name}' is not configured",
                code="PROVIDER_NOT_CONFIGURED", status_code=400,
            )
        return self._PROVIDERS[name]

    async def handle_webhook(self, params):
        self.webhook_calls.append(params)
        return {"success": True, "message": "ok", "event_type": "test.event"}

    async def initiate_payment(self, params):
        self.initiate_calls.append(params)
        self.request_seen.append(get_request_context() is not None)
        return {"success": True, "status_code": 200}

    async def onboard_merchant(self, params):
        self.connect_calls.append(("onboard_merchant", params))
        return {"success": True}

    async def create_onboarding_link(self, params):
        self.connect_calls.append(("create_onboarding_link", params))
        return {"success": True}

    async def get_merchant_status(self, params):
        self.connect_calls.append(("get_merchant_status", params))
        return {"success": True}

    async def connect_checkout(self, params):
        self.connect_calls.append(("connect_checkout", params))
        return {"success": True}

    async def update_merchant_fee(self, params):
        self.connect_calls.append(("update_merchant_fee", params))
        return {"success": True}


def _client(payments=None):
    payments = payments or _FakePayments()
    app = FastAPI()

    @app.exception_handler(KirakException)
    async def _kirak_handler(request: Request, exc: KirakException):
        return JSONResponse(status_code=exc.status_code, content=create_error_response(exc))

    app.include_router(get_router(payments), prefix="/payments")
    return TestClient(app), payments


class TestWebhookRouting:
    def test_known_service_reaches_handle_webhook(self):
        test_client, payments = _client()
        response = test_client.post("/payments/webhook/stripe", content=b'{"type":"test"}')
        assert response.status_code == 200
        assert len(payments.webhook_calls) == 1
        assert payments.webhook_calls[0]["service"] == "stripe"

    def test_custom_configured_provider_reaches_handle_webhook(self):
        """A custom provider is not blocked by a hardcoded allowlist; it only
        needs to be a configured instance (see docs 'Adding a Custom Payment Provider')."""
        test_client, payments = _client()
        response = test_client.post("/payments/webhook/acmepay", content=b'{"type":"test"}')
        assert response.status_code == 200
        assert payments.webhook_calls[0]["service"] == "acmepay"

    def test_unlisted_provider_is_rejected_before_handle_webhook(self):
        test_client, payments = _client()
        response = test_client.post("/payments/webhook/nope", content=b'{"type":"test"}')
        assert response.status_code == 400
        assert payments.webhook_calls == []

    def test_signature_is_read_from_the_providers_declared_header(self):
        test_client, payments = _client()
        test_client.post(
            "/payments/webhook/acmepay", content=b"{}",
            headers={"x-acme-signature": "abc", "stripe-signature": "wrong"},
        )
        assert payments.webhook_calls[0]["signature"] == "abc"

    def test_webhook_route_never_raises_modulenotfounderror(self):
        """Regression test for the broken '..utils.constants' import that made
        every webhook call fail before signature verification ran."""
        test_client, _ = _client()
        response = test_client.post("/payments/webhook/stripe", content=b"{}")
        assert response.status_code != 500


class TestDelegation:
    def test_initiate_sets_the_request_context_and_passes_the_body(self):
        test_client, payments = _client()
        response = test_client.post("/payments/initiate", json={"user_id": "42"})
        assert response.status_code == 200
        assert payments.initiate_calls == [{"user_id": "42"}]
        assert payments.request_seen == [True]

    def test_connect_routes_reach_their_operations(self):
        test_client, payments = _client()
        test_client.post("/payments/connect/onboard", json={"user_id": "1"})
        test_client.post("/payments/connect/onboard/refresh", json={"user_id": "1"})
        test_client.get("/payments/connect/account-status?user_id=1")
        test_client.post("/payments/connect/checkout", json={"user_id": "1"})
        test_client.put("/payments/connect/merchant-fee", json={"user_id": "1"})
        assert [name for name, _ in payments.connect_calls] == [
            "onboard_merchant", "create_onboarding_link", "get_merchant_status",
            "connect_checkout", "update_merchant_fee",
        ]

    def test_account_status_passes_both_identifiers(self):
        test_client, payments = _client()
        test_client.get("/payments/connect/account-status?user_id=0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001&stripe_account_id=acct_1")
        assert payments.connect_calls[0][1] == {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "stripe_account_id": "acct_1"}


class _FailingInitiatePayments(_FakePayments):
    """Stand-in whose initiate_payment raises, per the Tasks 9-12 contract."""

    async def initiate_payment(self, params):
        self.initiate_calls.append(params)
        raise KirakException("Payment parameters are required", code="MISSING_PARAMS", status_code=400)


class TestRouterRendersGlobalHandlerEnvelope:
    def test_initiate_payment_failure_renders_canonical_envelope(self):
        test_client, payments = _client(payments=_FailingInitiatePayments())
        response = test_client.post("/payments/initiate", json={"user_id": "42"})
        assert response.status_code == 400
        assert response.json() == {
            "statusCode": 400,
            "status": "error",
            "error": "MISSING_PARAMS",
            "message": "Payment parameters are required",
            "data": None,
        }


class TestRequireAuthDefaultsToTrue:
    def test_manifest_default_is_true(self):
        from kirak.core.manifest import PaymentsManifest
        assert PaymentsManifest().require_auth is True

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""PayPal provider: registration and webhook verification (online postback).

Fixture fixtures/paypal/payment_capture_completed.json is copied from the
verify-webhook-signature postback example at
https://developer.paypal.com/api/rest/webhooks/rest/ (fetched 2026-09-24): its
auth_algo, cert_url, transmission_id/_sig/_time are the webhook headers and its
webhook_event is the body. That example's webhook_id is 0NH55953DH663215D.
"""
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.payments.providers.registry import create_payments_registry
from kirak.payments.services.paypal import PayPalProvider

WEBHOOK_ID = "0NH55953DH663215D"
VERIFY_PATH = "/v1/notifications/verify-webhook-signature"


def _provider(fake_crud=None, **overrides):
    config = {
        "name": "main", "client_id": "cid", "client_secret": "csecret", "webhook_id": WEBHOOK_ID, **overrides,
    }
    payments = SimpleNamespace(_kirak=fake_crud, logger=MagicMock()) if fake_crud is not None else None
    return PayPalProvider(config=config, payments=payments)


def _params(fixture):
    return {
        "service": "main",
        "payload": fixture["body"].encode("utf-8"),
        "signature": fixture["headers"].get("paypal-transmission-sig"),
        "headers": dict(fixture["headers"]),
    }


def _verified(provider, status="SUCCESS"):
    provider._paypal_http = AsyncMock(return_value={"verification_status": status})
    return provider._paypal_http


class TestRegistration:
    def test_paypal_type_resolves_to_the_provider(self):
        assert create_payments_registry().resolve("paypal") is PayPalProvider

    def test_providers_route_lists_its_capabilities(self, open_payments):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from kirak.payments.router import get_router

        provider = _provider()
        module = open_payments()
        module._providers = SimpleNamespace(names=["main"])
        module._get_provider = lambda name=None: provider
        app = FastAPI()
        app.include_router(get_router(module), prefix="/payments")

        response = TestClient(app).get("/payments/providers")

        assert response.status_code == 200
        assert response.json()["data"]["providers"] == [{"name": "main", "type": "paypal", "capabilities": [
            "dispute_evidence", "dispute_read", "disputes", "off_session", "pause", "payment_methods",
            "subscription_cancel", "subscription_lifecycle", "subscription_update",
            "subscriptions",
        ]}]

    def test_unknown_environment_fails_early(self):
        with pytest.raises(ConfigurationError):
            _provider(environment="production")

    def test_live_environment_uses_the_live_base_url(self):
        assert _provider(environment="live").base_url == "https://api-m.paypal.com"

    def test_sandbox_is_the_default(self):
        assert _provider().base_url == "https://api-m.sandbox.paypal.com"


class TestWebhookVerification:
    async def test_success_dispatches_and_marks_the_event(self, fake_crud, payment_fixture):
        provider = _provider(fake_crud)
        verify = _verified(provider)
        provider._dispatch_event = AsyncMock(return_value={"success": True, "message": "handled"})

        result = await provider.handle_webhook(_params(payment_fixture("paypal", "payment_capture_completed")))

        assert result["status"] == "success"
        assert result["data"]["event_type"] == "PAYMENT.CAPTURE.COMPLETED"
        assert result["data"]["message"] == "handled"
        assert "success" not in result["data"]
        provider._dispatch_event.assert_awaited_once()
        assert provider._dispatch_event.await_args.args[0]["id"] == "WH-3F562076HD293871E-75F399086E414290U"
        assert verify.await_args.args == ("POST", VERIFY_PATH)
        [row] = fake_crud.rows("webhook_events")
        assert row["event_key"] == "paypal:main:WH-3F562076HD293871E-75F399086E414290U"

    async def test_postback_carries_the_headers_webhook_id_and_raw_body(self, fake_crud, payment_fixture):
        fixture = payment_fixture("paypal", "payment_capture_completed")
        provider = _provider(fake_crud)
        verify = _verified(provider)
        provider._dispatch_event = AsyncMock(return_value={"success": True})

        await provider.handle_webhook(_params(fixture))

        sent = verify.await_args.kwargs["content"]
        assert fixture["body"].encode("utf-8") in sent
        assert json.loads(sent) == {
            "auth_algo": "SHA256withRSA",
            "cert_url": "https://api.sandbox.paypal.com/v1/notifications/certs/CERT-360caa42-fca2a594-ab66f33d",
            "transmission_id": "db49fb10-1343-11ef-ac58-e32457403f67",
            "transmission_sig": fixture["headers"]["paypal-transmission-sig"],
            "transmission_time": "2024-05-16T05:19:23Z",
            "webhook_id": WEBHOOK_ID,
            "webhook_event": json.loads(fixture["body"]),
        }

    async def test_non_ascii_body_is_posted_back_byte_for_byte(self, fake_crud, payment_fixture):
        """Re-serialising would turn the UTF-8 bytes into \\u escapes and fail PayPal's check."""
        fixture = payment_fixture("paypal", "payment_capture_completed")
        body = fixture["body"].replace("Payment completed", "Pago completado caf" + chr(0xE9) + " " + chr(0x20AC)).encode("utf-8")
        provider = _provider(fake_crud)
        verify = _verified(provider)
        provider._dispatch_event = AsyncMock(return_value={"success": True})

        await provider.handle_webhook({**_params(fixture), "payload": body})

        assert body in verify.await_args.kwargs["content"]

    async def test_failure_is_rejected_before_dispatch(self, fake_crud, payment_fixture):
        provider = _provider(fake_crud)
        _verified(provider, status="FAILURE")
        provider._dispatch_event = AsyncMock()

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_params(payment_fixture("paypal", "payment_capture_completed")))

        assert ei.value.code == "INVALID_WEBHOOK_SIGNATURE"
        assert ei.value.status_code == 400
        provider._dispatch_event.assert_not_awaited()
        assert fake_crud.rows("webhook_events") == []

    @pytest.mark.parametrize("header", [
        "paypal-auth-algo", "paypal-cert-url", "paypal-transmission-id", "paypal-transmission-sig",
        "paypal-transmission-time",
    ])
    async def test_a_missing_header_is_rejected_without_calling_paypal(self, fake_crud, payment_fixture, header):
        params = _params(payment_fixture("paypal", "payment_capture_completed"))
        del params["headers"][header]
        provider = _provider(fake_crud)
        verify = _verified(provider)

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(params)

        assert ei.value.code == "MISSING_WEBHOOK_SIGNATURE"
        assert ei.value.status_code == 400
        verify.assert_not_awaited()

    async def test_header_names_are_matched_case_insensitively(self, fake_crud, payment_fixture):
        params = _params(payment_fixture("paypal", "payment_capture_completed"))
        params["headers"] = {k.upper(): v for k, v in params["headers"].items()}
        provider = _provider(fake_crud)
        _verified(provider)
        provider._dispatch_event = AsyncMock(return_value={"success": True})

        result = await provider.handle_webhook(params)

        assert result["status"] == "success"

    async def test_an_old_transmission_time_is_accepted_when_paypal_verifies_it(self, fake_crud, payment_fixture):
        """PayPal retries for up to 3 days and does not document re-signing a retry,
        so there is no freshness window: the 2024 time in the fixture still passes."""
        provider = _provider(fake_crud)
        _verified(provider)
        provider._dispatch_event = AsyncMock(return_value={"success": True})

        result = await provider.handle_webhook(_params(payment_fixture("paypal", "payment_capture_completed")))

        assert result["status"] == "success"
        provider._dispatch_event.assert_awaited_once()

    async def test_missing_webhook_id_is_a_configuration_error(self, fake_crud, payment_fixture):
        provider = _provider(fake_crud, webhook_id="")
        verify = _verified(provider)

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_params(payment_fixture("paypal", "payment_capture_completed")))

        assert ei.value.code == "WEBHOOK_SECRET_NOT_CONFIGURED"
        assert ei.value.status_code == 500
        verify.assert_not_awaited()

    async def test_invalid_json_is_rejected_without_calling_paypal(self, fake_crud, payment_fixture):
        params = _params(payment_fixture("paypal", "payment_capture_completed"))
        params["payload"] = b"not json"
        provider = _provider(fake_crud)
        verify = _verified(provider)

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(params)

        assert ei.value.code == "INVALID_JSON_PAYLOAD"
        verify.assert_not_awaited()

    async def test_a_duplicate_event_is_already_processed(self, fake_crud, payment_fixture):
        provider = _provider(fake_crud)
        _verified(provider)
        provider._dispatch_event = AsyncMock(return_value={"success": True})
        params = _params(payment_fixture("paypal", "payment_capture_completed"))

        await provider.handle_webhook(params)
        second = await provider.handle_webhook(params)

        assert second["data"]["already_processed"] is True
        assert second["data"]["event_type"] == "PAYMENT.CAPTURE.COMPLETED"
        provider._dispatch_event.assert_awaited_once()

    async def test_an_unhandled_event_succeeds_with_no_event(self, fake_crud, payment_fixture):
        from kirak.payments.operations.webhook import neutral_event

        provider = _provider(fake_crud)
        _verified(provider)
        fixture = payment_fixture("paypal", "payment_capture_completed")
        body = fixture["body"].replace("PAYMENT.CAPTURE.COMPLETED", "SOME.UNKNOWN.EVENT")

        result = await provider.handle_webhook({**_params(fixture), "payload": body.encode("utf-8")})

        assert result["status"] == "success"
        assert result["data"]["event_type"] == "SOME.UNKNOWN.EVENT"
        assert neutral_event(provider.EVENT_MAP.get(result["data"]["event_type"])) is None

    async def test_a_failed_handler_raises_and_is_not_marked(self, fake_crud, payment_fixture):
        provider = _provider(fake_crud)
        _verified(provider)
        provider._dispatch_event = AsyncMock(return_value={"success": False, "error": "boom"})

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_params(payment_fixture("paypal", "payment_capture_completed")))

        assert ei.value.code == "WEBHOOK_EVENT_PROCESSING_FAILED"
        assert fake_crud.rows("webhook_events") == []


def _route_client(provider):
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse
    from fastapi.testclient import TestClient

    from kirak.core.error_response import create_error_response
    from kirak.payments.payments import Payments
    from kirak.payments.router import get_router

    module = Payments()
    module._get_provider = lambda name=None: provider
    app = FastAPI()

    @app.exception_handler(KirakException)
    async def _handler(request: Request, exc: KirakException):
        return JSONResponse(status_code=exc.status_code, content=create_error_response(exc))

    app.include_router(get_router(module), prefix="/payments")
    return TestClient(app)


class TestWebhookRoute:
    """The signed fixture POSTed to /payments/webhook/<instance>, through the real router."""

    def test_a_verified_capture_completes_the_payment(self, fake_crud, payment_fixture):
        fixture = payment_fixture("paypal", "payment_capture_completed")
        fake_crud.rows("transactions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "transaction_id": "9P99943869582473S", "payment_service": "main",
            "payment_status": "pending", "user_id": "42", "currency": "USD",
        })
        provider = _provider(fake_crud)
        verify = _verified(provider)

        response = _route_client(provider).post(
            "/payments/webhook/main", content=fixture["body"].encode("utf-8"), headers=fixture["headers"],
        )

        assert response.status_code == 200
        data = response.json()["data"]
        assert (data["event_type"], data["event"], data["transaction_id"]) == (
            "PAYMENT.CAPTURE.COMPLETED", "payment_completed", "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001",
        )
        assert fixture["body"].encode("utf-8") in verify.await_args.kwargs["content"]
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"
        assert fake_crud.rows("transactions")[0]["transaction_id"] == "3Y662965014333303"

    def test_a_failed_verification_is_400(self, fake_crud, payment_fixture):
        fixture = payment_fixture("paypal", "payment_capture_completed")
        provider = _provider(fake_crud)
        _verified(provider, status="FAILURE")

        response = _route_client(provider).post(
            "/payments/webhook/main", content=fixture["body"].encode("utf-8"), headers=fixture["headers"],
        )

        assert response.status_code == 400
        assert response.json()["error"] == "INVALID_WEBHOOK_SIGNATURE"
        assert fake_crud.rows("webhook_events") == []


SANDBOX = "https://api-m.sandbox.paypal.com"
TOKEN_PATH = "/v1/oauth2/token"


class FakePayPal:
    """httpx MockTransport handler: issues tok-1, tok-2, ... from the OAuth endpoint and
    answers API calls from `api_responses` in order (last one repeats)."""

    def __init__(self, api_responses=None, expires_in=32400, token_response=None):
        self.api_responses = api_responses or [httpx.Response(200, json={"verification_status": "SUCCESS"})]
        self.expires_in = expires_in
        self.token_response = token_response
        self.token_requests = []
        self.api_requests = []

    def __call__(self, request):
        if request.url.path == TOKEN_PATH:
            self.token_requests.append(request)
            if self.token_response is not None:
                return self.token_response
            return httpx.Response(200, json={
                "access_token": f"tok-{len(self.token_requests)}", "token_type": "Bearer",
                "expires_in": self.expires_in,
            })
        self.api_requests.append(request)
        index = min(len(self.api_requests), len(self.api_responses)) - 1
        return self.api_responses[index]


def _wired(fake, **overrides):
    provider = _provider(**overrides)
    provider._http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    return provider


class TestPayPalHttp:
    """The httpx seam: client-credentials OAuth token, cached until shortly before expiry."""

    async def test_fetches_the_token_with_basic_auth_and_client_credentials(self):
        fake = FakePayPal()

        await _wired(fake)._paypal_http("POST", VERIFY_PATH, content=b"{}")

        [token_request] = fake.token_requests
        assert token_request.method == "POST"
        assert str(token_request.url) == SANDBOX + TOKEN_PATH
        assert token_request.headers["authorization"] == "Basic " + base64.b64encode(b"cid:csecret").decode()
        assert token_request.content == b"grant_type=client_credentials"
        assert token_request.headers["content-type"] == "application/x-www-form-urlencoded"

    async def test_the_live_environment_uses_the_live_hosts(self):
        fake = FakePayPal()

        await _wired(fake, environment="live")._paypal_http("GET", "/v1/x")

        assert str(fake.token_requests[0].url) == "https://api-m.paypal.com" + TOKEN_PATH
        assert str(fake.api_requests[0].url) == "https://api-m.paypal.com/v1/x"

    async def test_sends_the_bearer_token_and_caches_it(self):
        fake = FakePayPal()
        provider = _wired(fake)

        first = await provider._paypal_http("POST", VERIFY_PATH, content=b"{}")
        await provider._paypal_http("POST", VERIFY_PATH, content=b"{}")

        assert first == {"verification_status": "SUCCESS"}
        request = fake.api_requests[0]
        assert (str(request.url), request.headers["authorization"], request.content) == (
            SANDBOX + VERIFY_PATH, "Bearer tok-1", b"{}",
        )
        assert request.headers["content-type"] == "application/json"
        assert fake.api_requests[1].headers["authorization"] == "Bearer tok-1"
        assert len(fake.token_requests) == 1

    async def test_a_token_is_refreshed_before_it_expires(self):
        """expires_in within the 60 s margin counts as already expired."""
        fake = FakePayPal(expires_in=60)
        provider = _wired(fake)

        await provider._paypal_http("GET", "/v1/x")
        await provider._paypal_http("GET", "/v1/x")

        assert len(fake.token_requests) == 2
        assert fake.api_requests[1].headers["authorization"] == "Bearer tok-2"

    async def test_a_401_refreshes_the_token_and_retries_once(self):
        fake = FakePayPal(api_responses=[
            httpx.Response(401, json={"error": "invalid_token"}),
            httpx.Response(200, json={"verification_status": "SUCCESS"}),
        ])
        provider = _wired(fake)

        result = await provider._paypal_http("POST", VERIFY_PATH, content=b"{}")

        assert result == {"verification_status": "SUCCESS"}
        assert [r.headers["authorization"] for r in fake.api_requests] == ["Bearer tok-1", "Bearer tok-2"]
        assert fake.api_requests[1].content == b"{}"
        assert len(fake.token_requests) == 2

    async def test_a_second_401_is_raised_without_another_retry(self):
        fake = FakePayPal(api_responses=[httpx.Response(401, json={"error": "invalid_token"})])

        with pytest.raises(KirakException) as ei:
            await _wired(fake)._paypal_http("GET", "/v1/x")

        assert ei.value.code == "PAYPAL_ERROR"
        assert ei.value.details["status"] == 401
        assert len(fake.api_requests) == 2
        assert len(fake.token_requests) == 2

    async def test_other_4xx_are_not_retried(self):
        fake = FakePayPal(api_responses=[httpx.Response(422, json={"name": "UNPROCESSABLE_ENTITY"})])

        with pytest.raises(KirakException) as ei:
            await _wired(fake)._paypal_http("GET", "/v1/x")

        assert ei.value.code == "PAYPAL_ERROR"
        assert len(fake.api_requests) == 1
        assert len(fake.token_requests) == 1

    async def test_a_gateway_5xx_is_unavailable(self):
        from kirak.core.http import GatewayUnavailable

        fake = FakePayPal(api_responses=[httpx.Response(503, json={})])

        with pytest.raises(GatewayUnavailable):
            await _wired(fake)._paypal_http("POST", VERIFY_PATH, content=b"{}")
        assert len(fake.api_requests) == 1

    async def test_rejected_credentials_are_an_auth_failure_without_secrets(self, caplog):
        fake = FakePayPal(token_response=httpx.Response(
            401, json={"error": "invalid_client", "error_description": "Client Authentication failed"},
        ))
        provider = _wired(fake)

        with caplog.at_level("DEBUG"):
            with pytest.raises(KirakException) as ei:
                await provider._paypal_http("GET", "/v1/x")

        assert ei.value.code == "PAYPAL_AUTH_FAILED"
        assert ei.value.status_code == 502  # Kirak's credentials, not the caller's fault
        assert ei.value.details == {"status": 401}
        assert fake.api_requests == []
        for secret in ("csecret", base64.b64encode(b"cid:csecret").decode()):
            assert secret not in str(ei.value)
            assert secret not in json.dumps(ei.value.details)
            assert secret not in caplog.text

    async def test_an_oauth_5xx_is_unavailable(self):
        from kirak.core.http import GatewayUnavailable

        fake = FakePayPal(token_response=httpx.Response(503, json={}))

        with pytest.raises(GatewayUnavailable):
            await _wired(fake)._paypal_http("GET", "/v1/x")
        assert fake.api_requests == []

    async def test_a_token_response_without_access_token_is_an_auth_failure(self):
        fake = FakePayPal(token_response=httpx.Response(200, json={"token_type": "Bearer"}))

        with pytest.raises(KirakException) as ei:
            await _wired(fake)._paypal_http("GET", "/v1/x")

        assert ei.value.code == "PAYPAL_AUTH_FAILED"
        assert fake.api_requests == []

    async def test_extra_headers_are_sent_with_the_bearer_token_and_on_the_retry(self):
        fake = FakePayPal(api_responses=[
            httpx.Response(401, json={"error": "invalid_token"}),
            httpx.Response(201, json={"id": "O-1"}),
        ])

        await _wired(fake)._paypal_http("POST", "/v2/checkout/orders", json={}, headers={"PayPal-Request-Id": "k-1"})

        for request in fake.api_requests:
            assert request.headers["paypal-request-id"] == "k-1"
        assert fake.api_requests[1].headers["authorization"] == "Bearer tok-2"

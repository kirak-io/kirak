# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Paystack provider: registration, config, the httpx seam, and webhook verification.

The scheme follows Paystack's docs: `x-paystack-signature` is the lowercase hex HMAC-SHA512 of the raw body keyed
with the secret key; there is no timestamp. Events carry no id, so a delivery
is deduplicated on the sha256 of its raw body.
"""
import hashlib
import hmac
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.payments.providers.registry import create_payments_registry
from kirak.payments.services.paystack import PaystackProvider
from kirak.core.http import GatewayUnavailable

SECRET = "sk_test_kirakfixturesecret"
BODY = json.dumps({"event": "charge.success", "data": {"id": 1, "reference": "kirak-abc"}}).encode("utf-8")


def _provider(fake_crud=None, **overrides):
    config = {"name": "main", "secret_key": SECRET, **overrides}
    payments = SimpleNamespace(_kirak=fake_crud, logger=MagicMock()) if fake_crud is not None else None
    return PaystackProvider(config=config, payments=payments)


def _sign(body, secret=SECRET):
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha512).hexdigest()


def _params(body=BODY, signature=None):
    if signature is None:
        signature = _sign(body)
    return {"service": "main", "payload": body, "signature": signature, "headers": {"x-paystack-signature": signature}}


class TestRegistration:
    def test_paystack_type_resolves_to_the_provider(self):
        assert create_payments_registry().resolve("paystack") is PaystackProvider

    def test_one_host_for_test_and_live(self):
        assert _provider().base_url == "https://api.paystack.co"
        assert _provider(environment="live", secret_key="sk_live_x").base_url == "https://api.paystack.co"

    def test_test_is_the_default_environment(self):
        assert _provider().environment == "test"

    def test_unknown_environment_fails_early(self):
        with pytest.raises(ConfigurationError):
            _provider(environment="sandbox")

    def test_a_key_of_the_other_mode_fails_early(self):
        with pytest.raises(ConfigurationError):
            _provider(environment="live")
        with pytest.raises(ConfigurationError):
            _provider(secret_key="sk_live_x")

    def test_secret_key_is_required(self):
        with pytest.raises(ConfigurationError):
            _provider(secret_key="")

    def test_secret_key_is_a_secret_field(self):
        assert PaystackProvider.SECRET_FIELDS == ("secret_key",)
        assert PaystackProvider.WEBHOOK_SIGNATURE_HEADER == "x-paystack-signature"

    def test_amounts_are_subunits_x100_for_every_currency(self):
        assert PaystackProvider.MAJOR_UNITS is False
        assert PaystackProvider.CURRENCY_EXPONENTS == {"XOF": 2, "RWF": 2}



class TestWebhookVerification:
    async def test_a_valid_signature_dispatches_and_marks_the_body_hash(self, fake_crud):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock(return_value={"success": True, "message": "handled"})

        result = await provider.handle_webhook(_params())

        assert result["status"] == "success"
        assert result["data"]["event_type"] == "charge.success"
        assert result["data"]["message"] == "handled"
        assert "success" not in result["data"]
        assert provider._dispatch_event.await_args.args[0]["event"] == "charge.success"
        [row] = fake_crud.rows("webhook_events")
        assert row["event_key"] == f"paystack:main:{hashlib.sha256(BODY).hexdigest()}"

    async def test_an_invalid_signature_is_rejected_before_dispatch(self, fake_crud):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock()

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_params(signature=_sign(BODY, secret="sk_test_other")))

        assert ei.value.code == "INVALID_WEBHOOK_SIGNATURE"
        assert ei.value.status_code == 400
        provider._dispatch_event.assert_not_awaited()
        assert fake_crud.rows("webhook_events") == []

    async def test_a_changed_body_is_rejected(self, fake_crud):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock()
        params = _params()
        params["payload"] = BODY.replace(b"kirak-abc", b"kirak-abd")

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(params)

        assert ei.value.code == "INVALID_WEBHOOK_SIGNATURE"

    async def test_a_sha256_signature_is_rejected(self, fake_crud):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock()
        sha256 = hmac.new(SECRET.encode("utf-8"), BODY, hashlib.sha256).hexdigest()

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_params(signature=sha256))

        assert ei.value.code == "INVALID_WEBHOOK_SIGNATURE"

    @pytest.mark.parametrize("signature", [chr(0xE9) * 128, chr(0x20AC), "zz"])
    async def test_a_non_ascii_or_non_hex_signature_is_400(self, fake_crud, signature):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock()

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_params(signature=signature))

        assert ei.value.code == "INVALID_WEBHOOK_SIGNATURE"
        assert ei.value.status_code == 400
        provider._dispatch_event.assert_not_awaited()

    async def test_a_missing_signature_is_rejected(self, fake_crud):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock()

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook({"service": "main", "payload": BODY, "signature": None, "headers": {}})

        assert ei.value.code == "MISSING_WEBHOOK_SIGNATURE"
        assert ei.value.status_code == 400
        provider._dispatch_event.assert_not_awaited()

    async def test_the_signature_param_is_used_without_headers(self, fake_crud):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock(return_value={"success": True})

        result = await provider.handle_webhook({"service": "main", "payload": BODY, "signature": _sign(BODY)})

        assert result["status"] == "success"

    async def test_header_name_is_case_insensitive(self, fake_crud):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock(return_value={"success": True})
        params = _params()
        params["headers"] = {"X-Paystack-Signature": params["signature"]}

        result = await provider.handle_webhook(params)

        assert result["status"] == "success"

    async def test_a_str_payload_is_verified_as_utf8(self, fake_crud):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock(return_value={"success": True})
        params = _params()
        params["payload"] = BODY.decode("utf-8")

        result = await provider.handle_webhook(params)

        assert result["status"] == "success"

    async def test_invalid_json_with_a_valid_signature_is_rejected(self, fake_crud):
        provider = _provider(fake_crud)

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_params(body=b"not json"))

        assert ei.value.code == "INVALID_JSON_PAYLOAD"

    async def test_a_repeat_delivery_is_already_processed(self, fake_crud):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock(return_value={"success": True})

        await provider.handle_webhook(_params())
        second = await provider.handle_webhook(_params())

        assert second["data"]["already_processed"] is True
        assert second["data"]["event_type"] == "charge.success"
        provider._dispatch_event.assert_awaited_once()

    async def test_the_dedup_key_is_per_instance(self, fake_crud):
        first = _provider(fake_crud)
        first._dispatch_event = AsyncMock(return_value={"success": True})
        other = _provider(fake_crud, name="other")
        other._dispatch_event = AsyncMock(return_value={"success": True})

        await first.handle_webhook(_params())
        await other.handle_webhook(_params())

        other._dispatch_event.assert_awaited_once()

    async def test_a_failed_handler_raises_and_is_not_marked(self, fake_crud):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock(return_value={"success": False, "error": "boom"})

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_params())

        assert ei.value.code == "WEBHOOK_EVENT_PROCESSING_FAILED"
        assert ei.value.status_code == 500
        assert fake_crud.rows("webhook_events") == []

    async def test_an_unhandled_event_succeeds_with_no_event(self, fake_crud):
        from kirak.payments.operations.webhook import neutral_event

        provider = _provider(fake_crud)
        body = BODY.replace(b"charge.success", b"transfer.success")

        result = await provider.handle_webhook(_params(body=body))

        assert result["data"]["event_type"] == "transfer.success"
        assert neutral_event(provider.EVENT_MAP.get(result["data"]["event_type"])) is None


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
    """fixtures/paystack/charge_success.json: the body is the charge.success example of
    https://paystack.com/docs/payments/webhooks/ (the JSON the page renders, from
    github.com/PaystackOSS/doc-code-snippets src/doc/payments/webhooks/events/
    transaction-successful.json, fetched 2026-09-24), serialised compactly. The docs show
    no signature for it, so its x-paystack-signature was computed with this file's SECRET
    over the body exactly as stored."""

    def _pending(self, fake_crud):
        fake_crud.rows("transactions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "transaction_id": "qTPrJoy9Bx", "payment_service": "main", "payment_status": "pending",
            "user_id": "42", "amount": 10000, "quantity": 1, "currency": "NGN", "ipn_dump": {},
        })

    def test_a_signed_charge_success_completes_the_payment(self, fake_crud, payment_fixture):
        fixture = payment_fixture("paystack", "charge_success")
        self._pending(fake_crud)
        provider = _provider(fake_crud)
        verified = json.loads(fixture["body"])["data"]
        provider._paystack_http = AsyncMock(return_value=verified)

        response = _route_client(provider).post(
            "/payments/webhook/main", content=fixture["body"].encode("utf-8"), headers=fixture["headers"],
        )

        assert response.status_code == 200
        data = response.json()["data"]
        assert (data["event_type"], data["event"], data["transaction_id"], data["amount"], data["currency"]) == (
            "charge.success", "payment_completed", "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", 10000, "NGN",
        )
        provider._paystack_http.assert_awaited_once_with("GET", "/transaction/verify/qTPrJoy9Bx")
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"
        [event] = fake_crud.rows("webhook_events")
        assert event["event_key"] == "paystack:main:" + hashlib.sha256(fixture["body"].encode("utf-8")).hexdigest()

    def test_a_bad_signature_is_400(self, fake_crud, payment_fixture):
        fixture = payment_fixture("paystack", "charge_success")
        self._pending(fake_crud)
        provider = _provider(fake_crud, secret_key="sk_test_other")
        provider._paystack_http = AsyncMock()

        response = _route_client(provider).post(
            "/payments/webhook/main", content=fixture["body"].encode("utf-8"), headers=fixture["headers"],
        )

        assert response.status_code == 400
        assert response.json()["error"] == "INVALID_WEBHOOK_SIGNATURE"
        provider._paystack_http.assert_not_awaited()
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"
        assert fake_crud.rows("webhook_events") == []


def _wired(handler, **overrides):
    provider = _provider(**overrides)
    provider._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return provider


class TestPaystackHttp:
    async def test_sends_the_bearer_key_and_unwraps_data(self):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={"status": True, "message": "ok", "data": {"reference": "r"}})

        result = await _wired(handler)._paystack_http("POST", "/transaction/initialize", json={"amount": 100})

        assert result == {"reference": "r"}
        [request] = seen
        assert str(request.url) == "https://api.paystack.co/transaction/initialize"
        assert request.headers["authorization"] == f"Bearer {SECRET}"
        assert json.loads(request.content) == {"amount": 100}

    async def test_a_4xx_is_a_paystack_error_with_the_body(self):
        body = {"status": False, "message": "Duplicate Transaction Reference", "code": "duplicate_reference"}

        with pytest.raises(KirakException) as ei:
            await _wired(lambda r: httpx.Response(400, json=body))._paystack_http("POST", "/transaction/initialize")

        assert ei.value.code == "PAYSTACK_ERROR"
        assert ei.value.details == {"status": 400, "body": body}

    @pytest.mark.parametrize("status", [429, 500, 503])
    async def test_a_5xx_or_429_is_unavailable(self, status):
        with pytest.raises(GatewayUnavailable):
            await _wired(lambda r: httpx.Response(status, json={}))._paystack_http("GET", "/x")

    async def test_a_timeout_is_unavailable(self):
        def handler(request):
            raise httpx.ReadTimeout("slow", request=request)

        with pytest.raises(GatewayUnavailable):
            await _wired(handler)._paystack_http("GET", "/x")

    @pytest.mark.parametrize("body", [
        {"status": True}, {"status": False, "data": {}}, ["x"], {"status": True, "data": None},
        {"status": True, "data": "queued"},
    ])
    async def test_a_2xx_without_a_true_status_and_data_is_unavailable(self, body):
        with pytest.raises(GatewayUnavailable):
            await _wired(lambda r: httpx.Response(200, json=body))._paystack_http("GET", "/x")

    async def test_allow_no_data_accepts_a_true_status_without_data(self):
        """POST /subscription/disable answers only {status, message}
        (doc-code-snippets src/api/subscriptions/disable/response.json)."""
        body = {"status": True, "message": "Subscription disabled successfully"}

        result = await _wired(lambda r: httpx.Response(200, json=body))._paystack_http(
            "POST", "/subscription/disable", json={"code": "SUB_x", "token": "t"}, allow_no_data=True,
        )

        assert result is None

    @pytest.mark.parametrize("body", [{"status": False, "message": "no"}, ["x"], {"message": "ok"}])
    async def test_allow_no_data_still_needs_a_true_status(self, body):
        with pytest.raises(GatewayUnavailable):
            await _wired(lambda r: httpx.Response(200, json=body))._paystack_http("POST", "/x", allow_no_data=True)

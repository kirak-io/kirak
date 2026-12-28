# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Paddle provider: registration, the httpx seam, and webhook signature verification.

The signature scheme follows Paddle's docs:
`Paddle-Signature: ts=<unix>;h1=<hex>` (several h1 during secret rotation), HMAC-SHA256
with the destination secret over "<ts>:<raw body>".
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
from kirak.payments.services.paddle import PaddleProvider
from kirak.core.http import GatewayUnavailable

SECRET = "pdl_ntfset_secret"
BODY = json.dumps({
    "event_id": "evt_01", "event_type": "transaction.completed", "occurred_at": "2026-09-24T10:00:00Z",
    "notification_id": "ntf_01", "data": {"id": "txn_01"},
}).encode("utf-8")


def _provider(fake_crud=None, **overrides):
    config = {"name": "main", "api_key": "pdl_key", "webhook_secret": SECRET, **overrides}
    payments = SimpleNamespace(_kirak=fake_crud, logger=MagicMock()) if fake_crud is not None else None
    return PaddleProvider(config=config, payments=payments)


def _sign(body, ts="1671552777", secret=SECRET):
    return hmac.new(secret.encode("utf-8"), f"{ts}:".encode("utf-8") + body, hashlib.sha256).hexdigest()


def _params(body=BODY, header=None):
    if header is None:
        header = f"ts=1671552777;h1={_sign(body)}"
    return {"service": "main", "payload": body, "signature": header, "headers": {"Paddle-Signature": header}}


class TestRegistration:
    def test_paddle_type_resolves_to_the_provider(self):
        assert create_payments_registry().resolve("paddle") is PaddleProvider

    def test_sandbox_is_the_default(self):
        assert _provider().base_url == "https://sandbox-api.paddle.com"

    def test_production_uses_the_live_base_url(self):
        assert _provider(environment="production").base_url == "https://api.paddle.com"

    def test_unknown_environment_fails_early(self):
        with pytest.raises(ConfigurationError):
            _provider(environment="live")

    def test_api_key_is_required(self):
        with pytest.raises(ConfigurationError):
            _provider(api_key="")

    def test_amounts_are_iso_minor_units(self):
        assert PaddleProvider.MAJOR_UNITS is False
        assert PaddleProvider.CURRENCY_EXPONENTS == {}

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

        assert response.json()["data"]["providers"] == [{"name": "main", "type": "paddle", "capabilities": [
            "billing_portal", "off_session", "pause", "subscription_cancel", "subscription_lifecycle",
            "subscription_update", "subscriptions",
        ]}]


class TestWebhookVerification:
    async def test_a_valid_signature_dispatches_and_marks_the_event(self, fake_crud):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock(return_value={"success": True, "message": "handled"})

        result = await provider.handle_webhook(_params())

        assert result["status"] == "success"
        assert result["data"]["event_type"] == "transaction.completed"
        assert result["data"]["message"] == "handled"
        assert "success" not in result["data"]
        assert provider._dispatch_event.await_args.args[0]["event_id"] == "evt_01"
        [row] = fake_crud.rows("webhook_events")
        assert row["event_key"] == "paddle:main:evt_01"

    async def test_an_invalid_signature_is_rejected_before_dispatch(self, fake_crud):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock()

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_params(header=f"ts=1671552777;h1={_sign(BODY, secret='other')}"))

        assert ei.value.code == "INVALID_WEBHOOK_SIGNATURE"
        assert ei.value.status_code == 400
        provider._dispatch_event.assert_not_awaited()
        assert fake_crud.rows("webhook_events") == []

    async def test_a_changed_body_is_rejected(self, fake_crud):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock()
        params = _params()
        params["payload"] = BODY.replace(b"txn_01", b"txn_02")

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(params)

        assert ei.value.code == "INVALID_WEBHOOK_SIGNATURE"

    async def test_a_changed_timestamp_is_rejected(self, fake_crud):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock()

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_params(header=f"ts=1671552778;h1={_sign(BODY)}"))

        assert ei.value.code == "INVALID_WEBHOOK_SIGNATURE"

    @pytest.mark.parametrize("h1", [chr(0xE9) * 64, "zz", chr(0x20AC)])
    async def test_a_non_hex_h1_is_an_invalid_signature(self, fake_crud, h1):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock()

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_params(header=f"ts=1671552777;h1={h1}"))

        assert ei.value.code == "INVALID_WEBHOOK_SIGNATURE"
        assert ei.value.status_code == 400
        provider._dispatch_event.assert_not_awaited()

    async def test_any_matching_h1_is_accepted_during_secret_rotation(self, fake_crud):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock(return_value={"success": True})
        header = f"ts=1671552777;h1={_sign(BODY, secret='old')};h1={_sign(BODY)}"

        result = await provider.handle_webhook(_params(header=header))

        assert result["status"] == "success"

    async def test_an_old_timestamp_is_accepted(self, fake_crud):
        """No freshness window: Paddle retries for up to 3 days and does not document
        re-signing a retry. The 2022 ts above passes; replays are stopped by event dedup."""
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock(return_value={"success": True})

        result = await provider.handle_webhook(_params(header=f"ts=1000;h1={_sign(BODY, ts='1000')}"))

        assert result["status"] == "success"
        provider._dispatch_event.assert_awaited_once()

    @pytest.mark.parametrize("header", ["", "h1=abc", "ts=1671552777", "garbage"])
    async def test_a_missing_or_malformed_header_is_rejected(self, fake_crud, header):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock()
        params = _params(header=header)

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(params)

        assert ei.value.code == "MISSING_WEBHOOK_SIGNATURE"
        assert ei.value.status_code == 400
        provider._dispatch_event.assert_not_awaited()

    async def test_header_name_is_case_insensitive(self, fake_crud):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock(return_value={"success": True})
        params = _params()
        params["headers"] = {"PADDLE-SIGNATURE": params["signature"]}

        result = await provider.handle_webhook(params)

        assert result["status"] == "success"

    async def test_missing_webhook_secret_is_a_configuration_error(self, fake_crud):
        provider = _provider(fake_crud, webhook_secret="")

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_params())

        assert ei.value.code == "WEBHOOK_SECRET_NOT_CONFIGURED"
        assert ei.value.status_code == 500

    async def test_invalid_json_with_a_valid_signature_is_rejected(self, fake_crud):
        provider = _provider(fake_crud)
        body = b"not json"

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_params(body=body))

        assert ei.value.code == "INVALID_JSON_PAYLOAD"

    async def test_a_duplicate_event_is_already_processed(self, fake_crud):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock(return_value={"success": True})

        await provider.handle_webhook(_params())
        second = await provider.handle_webhook(_params())

        assert second["data"]["already_processed"] is True
        assert second["data"]["event_type"] == "transaction.completed"
        provider._dispatch_event.assert_awaited_once()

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
        body = BODY.replace(b"transaction.completed", b"product.created")

        result = await provider.handle_webhook(_params(body=body))

        assert result["data"]["event_type"] == "product.created"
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
    """fixtures/paddle/transaction_completed.json: the body is the transaction.completed
    example at https://developer.paddle.com/webhooks/transactions/transaction-completed
    (fetched 2026-09-24). The docs show no signature for it, so its Paddle-Signature was
    computed with this file's SECRET over the body exactly as stored."""

    def test_a_signed_completion_completes_the_payment(self, fake_crud, payment_fixture):
        fixture = payment_fixture("paddle", "transaction_completed")
        fake_crud.rows("transactions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "transaction_id": "txn_01hv8wptq8987qeep44cyrewp9", "payment_service": "main",
            "payment_status": "pending", "user_id": "42", "currency": "USD",
        })
        provider = _provider(fake_crud)

        response = _route_client(provider).post(
            "/payments/webhook/main", content=fixture["body"].encode("utf-8"), headers=fixture["headers"],
        )

        assert response.status_code == 200
        data = response.json()["data"]
        assert (data["event_type"], data["event"], data["transaction_id"], data["amount"]) == (
            "transaction.completed", "payment_completed", "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", 65215,
        )
        row = fake_crud.rows("transactions")[0]
        assert (row["payment_status"], row["net_amount"], row["subscription_id"]) == (
            "completed", 56589, "sub_01hv8x29kz0t586xy6zn1a62ny",
        )
        [event] = fake_crud.rows("webhook_events")
        assert event["event_key"] == "paddle:main:evt_01hv8x2axb33yr5y238zfwcn5p"

    def test_a_bad_signature_is_400(self, fake_crud, payment_fixture):
        fixture = payment_fixture("paddle", "transaction_completed")
        provider = _provider(fake_crud, webhook_secret="other")

        response = _route_client(provider).post(
            "/payments/webhook/main", content=fixture["body"].encode("utf-8"), headers=fixture["headers"],
        )

        assert response.status_code == 400
        assert response.json()["error"] == "INVALID_WEBHOOK_SIGNATURE"
        assert fake_crud.rows("webhook_events") == []


def _wired(handler, **overrides):
    provider = _provider(**overrides)
    provider._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return provider


class TestPaddleHttp:
    async def test_sends_the_bearer_key_and_version_and_unwraps_data(self):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={"data": {"id": "txn_01"}, "meta": {"request_id": "r"}})

        result = await _wired(handler)._paddle_http("POST", "/transactions", json={"items": []})

        assert result == {"id": "txn_01"}
        [request] = seen
        assert str(request.url) == "https://sandbox-api.paddle.com/transactions"
        assert request.headers["authorization"] == "Bearer pdl_key"
        assert request.headers["paddle-version"] == "1"
        assert json.loads(request.content) == {"items": []}

    async def test_production_host(self):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={"data": {}})

        await _wired(handler, environment="production")._paddle_http("GET", "/transactions/txn_01")

        assert str(seen[0].url) == "https://api.paddle.com/transactions/txn_01"

    async def test_a_4xx_is_a_paddle_error_with_the_body(self):
        body = {"error": {"type": "request_error", "code": "bad_request", "detail": "nope"}}

        with pytest.raises(KirakException) as ei:
            await _wired(lambda r: httpx.Response(400, json=body))._paddle_http("POST", "/adjustments", json={})

        assert ei.value.code == "PADDLE_ERROR"
        assert ei.value.details == {"status": 400, "body": body}

    async def test_a_5xx_is_unavailable(self):
        with pytest.raises(GatewayUnavailable):
            await _wired(lambda r: httpx.Response(503, json={}))._paddle_http("GET", "/x")

    async def test_a_2xx_without_data_is_unavailable(self):
        with pytest.raises(GatewayUnavailable):
            await _wired(lambda r: httpx.Response(200, json={"meta": {}}))._paddle_http("GET", "/x")

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Flutterwave provider: registration, config, the httpx seam, and webhook verification.

The scheme follows Flutterwave's docs: the v3 `verif-hash` header is the secret hash typed in the dashboard (a
static shared secret, not a signature), and events carry no id, so a delivery is
deduplicated on the sha256 of its raw body.

Fixtures (fixtures/flutterwave/): the bodies are the samples of
https://developer.flutterwave.com/docs/webhooks ("Successful Card Payment", "Failed
Payment" and "Refund" payloads, fetched 2026-09-25), serialised compactly; the docs
show no header values, so verif-hash is this file's SECRET_HASH.
"""
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.payments.providers.registry import create_payments_registry
from kirak.payments.services.flutterwave import FlutterwaveProvider
from kirak.core.http import GatewayUnavailable

SECRET = "FLWSECK_TEST-kirakfixturesecret-X"
SECRET_HASH = "kirak-fixture-secret-hash"
BODY = json.dumps({"event": "charge.completed", "data": {"id": 1, "tx_ref": "kirak-abc"}}).encode("utf-8")


def _provider(fake_crud=None, **overrides):
    config = {"name": "main", "secret_key": SECRET, "secret_hash": SECRET_HASH, **overrides}
    payments = SimpleNamespace(_kirak=fake_crud, logger=MagicMock()) if fake_crud is not None else None
    return FlutterwaveProvider(config=config, payments=payments)


def _params(body=BODY, verif_hash=SECRET_HASH):
    return {"service": "main", "payload": body, "signature": verif_hash, "headers": {"verif-hash": verif_hash}}


class TestRegistration:
    def test_flutterwave_type_resolves_to_the_provider(self):
        assert create_payments_registry().resolve("flutterwave") is FlutterwaveProvider

    def test_one_v3_host_for_test_and_live(self):
        assert _provider().base_url == "https://api.flutterwave.com/v3"
        assert _provider(environment="live", secret_key="FLWSECK-x").base_url == "https://api.flutterwave.com/v3"

    def test_test_is_the_default_environment(self):
        assert _provider().environment == "test"

    def test_unknown_environment_fails_early(self):
        with pytest.raises(ConfigurationError):
            _provider(environment="sandbox")

    @pytest.mark.parametrize("environment, key", [("live", SECRET), ("test", "FLWSECK-live")])
    def test_a_key_of_the_other_mode_is_only_logged(self, fake_crud, environment, key):
        """Only the test prefix is documented, so a mismatch warns and never rejects."""
        provider = _provider(fake_crud, environment=environment, secret_key=key)

        assert provider.environment == environment
        provider.logger.warning.assert_called_once()

    def test_a_matching_key_logs_no_warning(self, fake_crud):
        _provider(fake_crud).logger.warning.assert_not_called()

    @pytest.mark.parametrize("field", ["secret_key", "secret_hash"])
    def test_both_secrets_are_required(self, field):
        """Without a secret hash Flutterwave sends no verif-hash, so none is accepted."""
        with pytest.raises(ConfigurationError):
            _provider(**{field: ""})

    def test_secret_fields_and_header(self):
        assert FlutterwaveProvider.SECRET_FIELDS == ("secret_key", "secret_hash")
        assert FlutterwaveProvider.WEBHOOK_SIGNATURE_HEADER == "verif-hash"

    def test_amounts_are_major_units_with_iso_exponents(self):
        assert FlutterwaveProvider.MAJOR_UNITS is True
        assert FlutterwaveProvider.CURRENCY_EXPONENTS == {}


class TestCapabilities:
    def test_subscriptions_cancel_dispute_read_and_saved_cards(self):
        assert _provider().capabilities == frozenset({
            "subscriptions", "subscription_cancel", "dispute_read", "payment_methods", "off_session",
        })

    async def test_saving_a_card_while_paying_is_accepted(self, fake_crud):
        from kirak.payments.operations.initiate_payment import _initiate_payment

        provider = _provider(fake_crud)
        provider._flutterwave_http = AsyncMock(return_value={"link": "https://checkout.flutterwave.com/x"})
        module = SimpleNamespace(
            _get_provider=lambda name=None: provider, _logger=MagicMock(), _kirak=fake_crud, require_auth=False,
        )

        await _initiate_payment(module, "transactions", {
            "user_id": "42", "amount": 1000, "currency": "NGN", "name": "Plan", "type": "one_time",
            "payment_email": "a@b.com", "save_payment_method": True, "consent": {"text_version": "1"},
        })

        [row] = fake_crud.rows("transactions")
        assert row["payment_meta"]["save_payment_method"] is True
        assert row["payment_meta"]["consent"]["text_version"] == "1"


class TestWebhookVerification:
    async def test_a_valid_hash_dispatches_and_marks_the_body_hash(self, fake_crud):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock(return_value={"success": True, "message": "handled"})

        result = await provider.handle_webhook(_params())

        assert result["status"] == "success"
        assert result["data"]["event_type"] == "charge.completed"
        assert result["data"]["message"] == "handled"
        assert "success" not in result["data"]
        assert provider._dispatch_event.await_args.args[0] == "charge.completed"
        [row] = fake_crud.rows("webhook_events")
        assert row["event_key"] == f"flutterwave:main:{hashlib.sha256(BODY).hexdigest()}"

    @pytest.mark.parametrize("verif_hash", [
        "wrong-hash", SECRET_HASH + "x", SECRET_HASH[:-1], SECRET_HASH.upper(), SECRET,
    ])
    async def test_a_wrong_hash_is_rejected_before_dispatch(self, fake_crud, verif_hash):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock()

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_params(verif_hash=verif_hash))

        assert (ei.value.code, ei.value.status_code) == ("INVALID_WEBHOOK_SIGNATURE", 400)
        provider._dispatch_event.assert_not_awaited()
        assert fake_crud.rows("webhook_events") == []

    @pytest.mark.parametrize("verif_hash", [chr(0xE9) * 25, chr(0x20AC), SECRET_HASH[:-1] + chr(0xFF)])
    async def test_a_non_ascii_hash_is_400(self, fake_crud, verif_hash):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock()

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_params(verif_hash=verif_hash))

        assert (ei.value.code, ei.value.status_code) == ("INVALID_WEBHOOK_SIGNATURE", 400)
        provider._dispatch_event.assert_not_awaited()

    async def test_a_missing_hash_is_rejected(self, fake_crud):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock()

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook({"service": "main", "payload": BODY, "signature": None, "headers": {}})

        assert (ei.value.code, ei.value.status_code) == ("MISSING_WEBHOOK_SIGNATURE", 400)
        provider._dispatch_event.assert_not_awaited()

    async def test_the_signature_param_is_used_without_headers(self, fake_crud):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock(return_value={"success": True})

        result = await provider.handle_webhook({"service": "main", "payload": BODY, "signature": SECRET_HASH})

        assert result["status"] == "success"

    async def test_header_name_is_case_insensitive(self, fake_crud):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock(return_value={"success": True})
        params = _params()
        params["headers"] = {"Verif-Hash": SECRET_HASH}
        params["signature"] = None

        result = await provider.handle_webhook(params)

        assert result["status"] == "success"

    async def test_a_str_payload_is_accepted(self, fake_crud):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock(return_value={"success": True})
        params = _params()
        params["payload"] = BODY.decode("utf-8")

        result = await provider.handle_webhook(params)

        assert result["status"] == "success"

    @pytest.mark.parametrize("body", [b"not json", b"[1, 2]"])
    async def test_invalid_json_with_a_valid_hash_is_rejected(self, fake_crud, body):
        provider = _provider(fake_crud)

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_params(body=body))

        assert ei.value.code == "INVALID_JSON_PAYLOAD"

    async def test_a_repeat_delivery_is_already_processed(self, fake_crud):
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock(return_value={"success": True})

        await provider.handle_webhook(_params())
        second = await provider.handle_webhook(_params())

        assert second["data"]["already_processed"] is True
        assert second["data"]["event_type"] == "charge.completed"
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

        assert (ei.value.code, ei.value.status_code) == ("WEBHOOK_EVENT_PROCESSING_FAILED", 500)
        assert fake_crud.rows("webhook_events") == []

    @pytest.mark.parametrize("event", ["transfer.completed", "test_assess", "singlebillpayment.status"])
    async def test_an_unhandled_event_succeeds_with_no_event(self, fake_crud, event):
        from kirak.payments.operations.webhook import neutral_event

        provider = _provider(fake_crud)
        provider._flutterwave_http = AsyncMock()
        body = BODY.replace(b"charge.completed", event.encode("ascii"))

        result = await provider.handle_webhook(_params(body=body))

        assert result["data"]["event_type"] == event
        assert neutral_event(provider.EVENT_MAP.get(result["data"]["event_type"])) is None
        provider._flutterwave_http.assert_not_awaited()

    async def test_a_bare_refund_object_is_dispatched_as_a_refund(self, fake_crud, payment_fixture):
        fixture = payment_fixture("flutterwave", "refund")
        provider = _provider(fake_crud)
        provider._dispatch_event = AsyncMock(return_value={"success": True})

        result = await provider.handle_webhook(_params(body=fixture["body"].encode("utf-8")))

        assert result["data"]["event_type"] == "refund"
        assert provider._dispatch_event.await_args.args[0] == "refund"

    async def test_an_object_of_another_shape_is_unhandled(self, fake_crud):
        provider = _provider(fake_crud)
        provider._flutterwave_http = AsyncMock()

        result = await provider.handle_webhook(_params(body=b'{"id": 1, "status": "x"}'))

        assert result["data"]["event_type"] == ""
        provider._flutterwave_http.assert_not_awaited()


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
    """fixtures/flutterwave/charge_completed.json through POST /payments/webhook/main."""

    def _pending(self, fake_crud):
        fake_crud.rows("transactions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "transaction_id": "Links-616626414629", "payment_service": "main", "payment_status": "pending",
            "user_id": "42", "amount": 10000, "quantity": 1, "currency": "NGN", "ipn_dump": {},
        })

    def test_a_charge_completed_with_the_hash_completes_after_re_verify(self, fake_crud, payment_fixture):
        fixture = payment_fixture("flutterwave", "charge_completed")
        self._pending(fake_crud)
        provider = _provider(fake_crud)
        verified = json.loads(fixture["body"])["data"]
        provider._flutterwave_http = AsyncMock(return_value=verified)

        response = _route_client(provider).post(
            "/payments/webhook/main", content=fixture["body"].encode("utf-8"), headers=fixture["headers"],
        )

        assert response.status_code == 200
        data = response.json()["data"]
        assert (data["event_type"], data["event"], data["transaction_id"], data["amount"], data["currency"]) == (
            "charge.completed", "payment_completed", "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", 10000, "NGN",
        )
        provider._flutterwave_http.assert_awaited_once_with("GET", "/transactions/285959875/verify", allow_no_data=True)
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"
        [event] = fake_crud.rows("webhook_events")
        assert event["event_key"] == "flutterwave:main:" + hashlib.sha256(fixture["body"].encode("utf-8")).hexdigest()

    def test_a_wrong_hash_is_400(self, fake_crud, payment_fixture):
        fixture = payment_fixture("flutterwave", "charge_completed")
        self._pending(fake_crud)
        provider = _provider(fake_crud, secret_hash="another-hash")
        provider._flutterwave_http = AsyncMock()

        response = _route_client(provider).post(
            "/payments/webhook/main", content=fixture["body"].encode("utf-8"), headers=fixture["headers"],
        )

        assert response.status_code == 400
        assert response.json()["error"] == "INVALID_WEBHOOK_SIGNATURE"
        provider._flutterwave_http.assert_not_awaited()
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"
        assert fake_crud.rows("webhook_events") == []

    def test_a_missing_hash_is_400(self, fake_crud, payment_fixture):
        fixture = payment_fixture("flutterwave", "charge_completed")
        self._pending(fake_crud)
        provider = _provider(fake_crud)
        provider._flutterwave_http = AsyncMock()

        response = _route_client(provider).post(
            "/payments/webhook/main", content=fixture["body"].encode("utf-8"),
            headers={"content-type": "application/json"},
        )

        assert response.status_code == 400
        provider._flutterwave_http.assert_not_awaited()
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"


def _wired(handler, **overrides):
    provider = _provider(**overrides)
    provider._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return provider


class TestFlutterwaveHttp:
    async def test_sends_the_bearer_key_and_unwraps_data(self):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={"status": "success", "message": "Hosted Link", "data": {"link": "l"}})

        result = await _wired(handler)._flutterwave_http("POST", "/payments", json={"amount": "10.50"})

        assert result == {"link": "l"}
        [request] = seen
        assert str(request.url) == "https://api.flutterwave.com/v3/payments"
        assert request.headers["authorization"] == f"Bearer {SECRET}"
        assert json.loads(request.content) == {"amount": "10.50"}

    async def test_query_params_are_sent(self):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={"status": "success", "data": {"id": 1}})

        await _wired(handler)._flutterwave_http(
            "GET", "/transactions/verify_by_reference", params={"tx_ref": "kirak-abc"},
        )

        assert str(seen[0].url) == "https://api.flutterwave.com/v3/transactions/verify_by_reference?tx_ref=kirak-abc"

    async def test_a_4xx_is_a_flutterwave_error_with_the_body(self):
        body = {"status": "error", "message": "Invalid currency", "data": None}

        with pytest.raises(KirakException) as ei:
            await _wired(lambda r: httpx.Response(400, json=body))._flutterwave_http("POST", "/payments")

        assert ei.value.code == "FLUTTERWAVE_ERROR"
        assert ei.value.details == {"status": 400, "body": body}

    @pytest.mark.parametrize("status, body", [
        (429, {}), (500, {"error_id": "e", "message": "x", "code": "app_error"}), (503, {}),
    ])
    async def test_a_5xx_or_429_is_unavailable(self, status, body):
        with pytest.raises(GatewayUnavailable):
            await _wired(lambda r: httpx.Response(status, json=body))._flutterwave_http("GET", "/x")

    async def test_a_timeout_is_unavailable(self):
        def handler(request):
            raise httpx.ReadTimeout("slow", request=request)

        with pytest.raises(GatewayUnavailable):
            await _wired(handler)._flutterwave_http("GET", "/x")

    async def test_an_unreadable_2xx_is_unavailable(self):
        with pytest.raises(GatewayUnavailable):
            await _wired(lambda r: httpx.Response(200, text="<html>"))._flutterwave_http("GET", "/x")

    @pytest.mark.parametrize("body", [
        {"status": "success"}, {"status": "error", "data": {}}, ["x"], {"status": "success", "data": None},
        {"status": "success", "data": "queued"}, {"status": "error", "message": "x", "data": None},
    ])
    async def test_a_2xx_without_success_and_data_is_unavailable(self, body):
        with pytest.raises(GatewayUnavailable):
            await _wired(lambda r: httpx.Response(200, json=body))._flutterwave_http("GET", "/x")

    @pytest.mark.parametrize("status", [200, 400, 404])
    async def test_allow_no_data_returns_none_for_the_not_found_answer(self, status):
        """docs/transaction-verification: {"status": "error", "message": "No transaction was
        found for this id", "data": null}."""
        body = {"status": "error", "message": "No transaction was found for this id", "data": None}

        result = await _wired(lambda r: httpx.Response(status, json=body))._flutterwave_http(
            "GET", "/transactions/1/verify", allow_no_data=True,
        )

        assert result is None

    @pytest.mark.parametrize("status", [400, 404])
    async def test_allow_no_data_treats_another_4xx_error_as_unknown(self, status):
        """Only Flutterwave's documented not-found message means "no transaction"; any
        other 400/404 on a verify endpoint is an unknown outcome."""
        body = {"status": "error", "message": "Invalid transaction id", "data": None}

        with pytest.raises(GatewayUnavailable):
            await _wired(lambda r: httpx.Response(status, json=body))._flutterwave_http(
                "GET", "/transactions/1/verify", allow_no_data=True,
            )

    async def test_allow_no_data_treats_another_2xx_error_as_unknown(self):
        body = {"status": "error", "message": "Something else", "data": None}

        with pytest.raises(GatewayUnavailable):
            await _wired(lambda r: httpx.Response(200, json=body))._flutterwave_http(
                "GET", "/transactions/1/verify", allow_no_data=True,
            )

    async def test_allow_no_data_never_hides_a_bad_key(self):
        body = {"status": "error", "message": "Authorization required", "data": None}

        with pytest.raises(KirakException) as ei:
            await _wired(lambda r: httpx.Response(401, json=body))._flutterwave_http(
                "GET", "/transactions/1/verify", allow_no_data=True,
            )

        assert ei.value.details["status"] == 401

    async def test_allow_bare_returns_an_object_without_envelope(self):
        """ref/get-transaction-refunds shows GET /v3/refunds/{id} without the envelope."""
        refund = {"id": 99025, "amount_refunded": 100, "status": "completed-mpgs", "transaction_id": 9231836}

        result = await _wired(lambda r: httpx.Response(200, json=refund))._flutterwave_http(
            "GET", "/refunds/99025", allow_bare=True,
        )

        assert result == refund

    async def test_envelope_returns_the_whole_checked_body(self):
        """ref/get-all-subscriptions keeps paging in meta.page_info."""
        body = {"status": "success", "meta": {"page_info": {"total_pages": 2}}, "data": [{"id": 4147}]}

        result = await _wired(lambda r: httpx.Response(200, json=body))._flutterwave_http(
            "GET", "/subscriptions", envelope=True,
        )

        assert result == body

    @pytest.mark.parametrize("body", [
        {"status": "success"}, {"status": "error", "message": "x", "data": []}, {"status": "error", "data": None},
    ])
    async def test_envelope_still_rejects_a_body_without_success_and_data(self, body):
        with pytest.raises(GatewayUnavailable):
            await _wired(lambda r: httpx.Response(200, json=body))._flutterwave_http(
                "GET", "/subscriptions", envelope=True,
            )

    async def test_allow_bare_still_unwraps_an_envelope(self):
        body = {"status": "success", "data": {"id": 1}}

        result = await _wired(lambda r: httpx.Response(200, json=body))._flutterwave_http(
            "GET", "/refunds/1", allow_bare=True,
        )

        assert result == {"id": 1}


class TestLegacyFormat:
    """An account whose webhook is still on the legacy format sends
    {"id", "txRef", "status", "event.type"}; it was recorded as processed and ignored,
    leaving a paid row PENDING."""

    async def test_a_legacy_payment_is_handled_as_charge_completed(self, fake_crud):
        provider = _provider(fake_crud)
        provider._on_charge_completed = AsyncMock(return_value={"success": True, "message": "handled"})
        body = json.dumps({
            "id": 7841, "txRef": "kirak-abc", "status": "successful", "event.type": "CARD_TRANSACTION",
        }).encode("utf-8")

        result = await provider.handle_webhook(_params(body))

        provider._on_charge_completed.assert_awaited_once_with({"id": 7841, "tx_ref": "kirak-abc", "status": "successful"})
        assert result["data"]["event_type"] == "charge.completed"

    async def test_a_body_of_unknown_shape_is_logged_as_a_warning(self, fake_crud):
        provider = _provider(fake_crud)
        await provider.handle_webhook(_params(json.dumps({"something": 1}).encode("utf-8")))
        assert any("unknown shape" in str(c.args[0]) for c in provider.logger.warning.call_args_list)

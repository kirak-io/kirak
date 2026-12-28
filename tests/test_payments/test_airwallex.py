# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Airwallex provider: config, token cache, webhook signature, payment links, refunds and
read-only disputes.

Only the _airwallex_http seam is mocked, except in TestToken, which mocks
http.request_json to exercise the login cache and the 401 retry. Fixture
fixtures/airwallex/payment_link_paid.json follows the event envelope of
https://www.airwallex.com/docs/developer-tools/webhooks/listen-for-webhook-events
(fetched 2026-09-25) with a PaymentLink object; its x-signature is computed here.
"""
import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.payments.operations.webhook import neutral_event
from kirak.payments.providers.registry import create_payments_registry
from kirak.payments.services.airwallex import AirwallexProvider
from kirak.core.http import GatewayUnavailable
from tests.test_payments.conftest import fake_http

SECRET = "kirak-fixture-airwallex-secret"
TS = "1757872222592"
LINK_ID = "lnk_1"
INTENT_ID = "int_1"


def _provider(fake_crud=None, **overrides):
    config = {"name": "main", "client_id": "cid", "api_key": "key", "webhook_secret": SECRET, **overrides}
    payments = SimpleNamespace(_kirak=fake_crud, logger=MagicMock()) if fake_crud is not None else None
    return AirwallexProvider(config=config, payments=payments)


def _gateway(provider, responses):
    provider.calls = fake_http(provider, "_airwallex_http", responses)
    return provider


def _signed(body, secret=SECRET, ts=TS):
    payload = json.dumps(body).encode() if not isinstance(body, bytes) else body
    signature = hmac.new(secret.encode(), ts.encode() + payload, hashlib.sha256).hexdigest()
    return {"service": "main", "payload": payload, "headers": {"x-timestamp": ts, "x-signature": signature}}


def _event(name, obj, event_id="evt_1"):
    return {"id": event_id, "name": name, "account_id": "acct", "data": {"object": obj}, "created_at": "2026-09-25T00:00:00Z"}


def _row(fake_crud, **overrides):
    row = {
        "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "transaction_id": "kirak-ref", "payment_service": "main", "payment_status": "pending", "user_id": "42",
        "amount": 16515, "quantity": 1, "currency": "EUR", "ipn_dump": {"airwallex_link_id": LINK_ID}, **overrides,
    }
    fake_crud.rows("transactions").append(row)
    return row


def _link(**overrides):
    return {
        "id": LINK_ID, "reference": "kirak-ref", "status": "PAID", "latest_successful_payment_intent_id": INTENT_ID,
        "metadata": {"kirak_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "kirak_instance": "main", "kirak_reference": "kirak-ref"}, **overrides,
    }


def _intent(**overrides):
    return {"id": INTENT_ID, "status": "SUCCEEDED", "amount": 165.15, "captured_amount": 165.15, "currency": "EUR", **overrides}


def _paid_responses(link=None, intent=None):
    return {
        ("GET", f"/api/v1/pa/payment_links/{LINK_ID}"): link or _link(),
        ("GET", f"/api/v1/pa/payment_intents/{INTENT_ID}"): intent or _intent(),
    }


def _neutral(result):
    if result["data"].get("already_processed"):
        return None
    return neutral_event(AirwallexProvider.EVENT_MAP.get(result["data"]["event_type"]))


class TestConfig:
    def test_type_resolves(self):
        assert create_payments_registry().resolve("airwallex") is AirwallexProvider

    def test_hosts(self):
        assert _provider().base_url == "https://api-demo.airwallex.com"
        assert _provider(environment="production").base_url == "https://api.airwallex.com"

    @pytest.mark.parametrize("config", [{"environment": "live"}, {"client_id": ""}, {"api_key": ""}, {"webhook_secret": ""}])
    def test_bad_config_fails_early(self, config):
        with pytest.raises(ConfigurationError):
            _provider(**config)

    def test_capabilities(self):
        assert _provider().capabilities == frozenset({"dispute_read"})


class TestToken:
    async def test_the_token_is_cached_and_a_401_fetches_a_new_one_once(self):
        provider = _provider()
        expires = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
        unauthorized = KirakException("401", code="AIRWALLEX_ERROR", status_code=400, details={"status": 401})
        calls = []

        async def request(client, method, url, **kw):
            calls.append((method, url, kw.get("headers")))
            if url.endswith("/authentication/login"):
                return {"token": f"t{len(calls)}", "expires_at": expires}
            if len([c for c in calls if not c[1].endswith("login")]) == 2:
                raise unauthorized
            return {"ok": True}

        with patch("kirak.payments.services.airwallex.http.request_json", side_effect=request):
            await provider._airwallex_http("GET", "/a")
            await provider._airwallex_http("GET", "/b")

        logins = [c for c in calls if c[1].endswith("login")]
        assert len(logins) == 2
        assert logins[0][2] == {"x-client-id": "cid", "x-api-key": "key"}
        assert calls[-1][2]["Authorization"] == "Bearer t4"

    async def test_an_expiring_token_is_refreshed(self):
        provider = _provider()
        provider._token, provider._token_expires = "old", datetime.now(timezone.utc) + timedelta(seconds=30)
        with patch("kirak.payments.services.airwallex.http.request_json", new=AsyncMock(return_value={"token": "new"})):
            assert await provider._access_token() == "new"


class TestInitiate:
    async def test_creates_a_single_use_link_with_the_reference(self, fake_crud):
        provider = _gateway(_provider(fake_crud), {("POST", "/api/v1/pa/payment_links/create"): {"id": LINK_ID, "url": "https://pay/x"}})

        result = await provider.initiate_payment({"user_id": "42", "amount": 16515, "currency": "eur", "name": "Pro", "type": "one_time"})

        [row] = fake_crud.rows("transactions")
        body = provider.calls[0].json
        assert body["reference"] == row["transaction_id"] and body["reusable"] is False
        assert (body["amount"], body["currency"]) == (165.15, "EUR")
        assert body["metadata"]["kirak_transaction_id"] == str(row["id"])
        assert row["ipn_dump"]["airwallex_link_id"] == LINK_ID
        assert result["data"]["url"] == "https://pay/x"

    async def test_unknown_outcome_marks_the_row_failed(self, fake_crud):
        provider = _gateway(_provider(fake_crud), {("POST", "/api/v1/pa/payment_links/create"): GatewayUnavailable("AIRWALLEX", "x")})
        with pytest.raises(GatewayUnavailable):
            await provider.initiate_payment({"user_id": "1", "amount": 100, "currency": "EUR", "type": "one_time"})
        assert fake_crud.rows("transactions")[0]["payment_status"] == "failed"  # The buyer never got the checkout


class TestLinkPaid:
    async def test_completes_once_after_re_reading_link_and_intent(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), _paid_responses())

        result = await provider.handle_webhook(_signed(_event("payment_link.paid", _link())))
        again = await provider.handle_webhook(_signed(_event("payment_link.paid", _link(), event_id="evt_2")))

        assert _neutral(result) == "payment_completed"
        assert (result["data"]["amount"], result["data"]["currency"]) == (16515, "EUR")
        row = fake_crud.rows("transactions")[0]
        assert row["payment_status"] == "completed"
        assert row["ipn_dump"]["airwallex_payment_intent_id"] == INTENT_ID
        assert again["data"]["already_processed"] is True

    @pytest.mark.parametrize("link, intent", [
        ({"status": "unpaid"}, {}), ({"reference": "kirak-other"}, {}), ({"metadata": {"kirak_instance": "other"}}, {}),
        ({}, {"status": "REQUIRES_PAYMENT_METHOD"}), ({}, {"currency": "USD"}), ({}, {"amount": 165.14, "captured_amount": 165.14}),
    ])
    async def test_an_unconfirmed_payment_fails_the_webhook_without_a_write(self, fake_crud, link, intent):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), _paid_responses(_link(**link), _intent(**intent)))
        with pytest.raises(KirakException):
            await provider.handle_webhook(_signed(_event("payment_link.paid", _link())))
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"
        assert fake_crud.rows("webhook_events") == []

    async def test_another_link_of_the_reference_is_not_trusted(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {})
        result = await provider.handle_webhook(_signed(_event("payment_link.paid", _link(id="lnk_other"))))
        assert _neutral(result) is None
        assert provider.calls == []

    async def test_a_row_whose_create_answer_was_lost_completes_from_the_event_link(self, fake_crud):
        _row(fake_crud, ipn_dump={})
        provider = _gateway(_provider(fake_crud), _paid_responses())

        result = await provider.handle_webhook(_signed(_event("payment_link.paid", _link())))

        assert _neutral(result) == "payment_completed"
        assert fake_crud.rows("transactions")[0]["ipn_dump"]["airwallex_link_id"] == LINK_ID

    async def test_a_foreign_reference_writes_nothing(self, fake_crud):
        _row(fake_crud, payment_service="other")
        result = await _gateway(_provider(fake_crud), {}).handle_webhook(_signed(_event("payment_link.paid", _link())))
        assert result["data"]["already_processed"] is True


class TestSignature:
    @pytest.mark.parametrize("headers", [
        {"x-timestamp": TS, "x-signature": "0" * 64},
        {"x-timestamp": "1", "x-signature": None},
        {"x-timestamp": TS, "x-signature": chr(233) * 64},
    ])
    async def test_a_bad_signature_is_400(self, fake_crud, headers):
        params = _signed(_event("payment_link.paid", _link()))
        if headers["x-signature"] is None:
            headers["x-signature"] = params["headers"]["x-signature"]
        params["headers"] = headers
        with pytest.raises(KirakException) as exc:
            await _gateway(_provider(fake_crud), {}).handle_webhook(params)
        assert (exc.value.code, exc.value.status_code) == ("INVALID_WEBHOOK_SIGNATURE", 400)

    async def test_missing_headers_are_400(self, fake_crud):
        params = _signed(_event("payment_link.paid", _link()))
        params["headers"] = {"x-signature": params["headers"]["x-signature"]}
        with pytest.raises(KirakException) as exc:
            await _provider(fake_crud).handle_webhook(params)
        assert exc.value.code == "MISSING_WEBHOOK_SIGNATURE"

    async def test_repeats_are_deduplicated_by_event_id(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), _paid_responses())
        await provider.handle_webhook(_signed(_event("payment_link.paid", _link())))
        again = await provider.handle_webhook(_signed(_event("payment_link.paid", _link())))
        assert again["data"]["already_processed"] is True
        assert fake_crud.rows("webhook_events")[0]["event_key"] == "airwallex:main:evt_1"


class TestRefunds:
    def _completed(self, fake_crud):
        return _row(fake_crud, payment_status="completed", ipn_dump={"airwallex_link_id": LINK_ID, "airwallex_payment_intent_id": INTENT_ID})

    async def test_an_accepted_refund_is_recorded(self, fake_crud):
        self._completed(fake_crud)
        provider = _gateway(_provider(fake_crud), {("POST", "/api/v1/pa/refunds/create"): {"id": "rfd_1", "status": "ACCEPTED", "amount": 65.15}})

        result = await provider.refund_payment({"payment_id": "kirak-ref", "amount": 6515})

        body = provider.calls[0].json
        assert (body["payment_intent_id"], body["amount"], len(body["request_id"])) == (INTENT_ID, 65.15, 36)
        assert body["metadata"] == {"kirak_reference": "kirak-ref", "kirak_instance": "main"}
        assert result["data"]["payment_status"] == "partially_refunded"

    async def test_a_retried_refund_reuses_its_request_id(self, fake_crud):
        self._completed(fake_crud)
        provider = _gateway(_provider(fake_crud), {("POST", "/api/v1/pa/refunds/create"): {"id": "rfd_1", "status": "RECEIVED", "amount": 65.15}})

        for key in ("r1", "r1", "r2"):
            await provider.refund_payment({"payment_id": "kirak-ref", "amount": 6515, "idempotency_key": key})

        ids = [call.json["request_id"] for call in provider.calls]
        assert ids[0] == ids[1] != ids[2]
        assert ids[0].startswith("kirak-")

    async def test_a_received_refund_is_recorded_by_the_webhook(self, fake_crud):
        self._completed(fake_crud)
        refund = {"id": "rfd_1", "status": "ACCEPTED", "amount": 165.15, "currency": "EUR", "payment_intent_id": INTENT_ID,
                  "metadata": {"kirak_reference": "kirak-ref", "kirak_instance": "main"}}
        provider = _gateway(_provider(fake_crud), {
            ("POST", "/api/v1/pa/refunds/create"): {"id": "rfd_1", "status": "RECEIVED", "amount": 165.15},
            ("GET", "/api/v1/pa/refunds/rfd_1"): refund,
        })

        await provider.refund_payment({"payment_id": "kirak-ref"})
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"
        result = await provider.handle_webhook(_signed(_event("refund.accepted", {"id": "rfd_1"})))
        again = await provider.handle_webhook(_signed(_event("refund.settled", {"id": "rfd_1"}, event_id="evt_2")))

        assert _neutral(result) == "refund_completed"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "refunded"
        assert again["data"]["already_processed"] is True

    async def test_a_refund_of_another_intent_is_foreign(self, fake_crud):
        self._completed(fake_crud)
        provider = _gateway(_provider(fake_crud), {("GET", "/api/v1/pa/refunds/rfd_1"): {
            "id": "rfd_1", "status": "ACCEPTED", "amount": 1, "payment_intent_id": "int_other", "metadata": {"kirak_reference": "kirak-ref"},
        }})
        result = await provider.handle_webhook(_signed(_event("refund.accepted", {"id": "rfd_1"})))
        assert result["data"]["already_processed"] is True

    async def test_a_refund_before_completion_is_409(self, fake_crud):
        _row(fake_crud)
        with pytest.raises(KirakException) as exc:
            await _gateway(_provider(fake_crud), {}).refund_payment({"payment_id": "kirak-ref"})
        assert exc.value.status_code == 409


class TestDisputes:
    async def test_get_dispute(self, fake_crud):
        provider = _gateway(_provider(fake_crud), {("GET", "/api/v1/pa/payment_disputes/dsp_1"): {"id": "dsp_1", "status": "REQUIRES_RESPONSE"}})
        result = await provider.get_dispute({"dispute_id": "dsp_1"})
        assert result["data"]["status"] == "REQUIRES_RESPONSE"

    async def test_a_dispute_is_reported_for_the_intent_that_completed_the_row(self, fake_crud):
        _row(fake_crud, payment_status="completed", ipn_dump={"airwallex_link_id": LINK_ID, "airwallex_payment_intent_id": INTENT_ID})
        provider = _gateway(_provider(fake_crud), {
            ("GET", "/api/v1/pa/payment_disputes/dsp_1"): {"id": "dsp_1", "status": "REQUIRES_RESPONSE", "payment_intent_id": INTENT_ID, "amount": 165.15, "currency": "EUR"},
            ("GET", f"/api/v1/pa/payment_intents/{INTENT_ID}"): _intent(merchant_order_id="kirak-ref"),
        })

        result = await provider.handle_webhook(_signed(_event("payment_dispute.requires_response", {"id": "dsp_1"})))

        assert _neutral(result) == "dispute_created"
        assert result["data"]["amount"] == 16515
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_a_dispute_of_an_unknown_intent_is_foreign(self, fake_crud):
        provider = _gateway(_provider(fake_crud), {
            ("GET", "/api/v1/pa/payment_disputes/dsp_1"): {"id": "dsp_1", "payment_intent_id": INTENT_ID},
            ("GET", f"/api/v1/pa/payment_intents/{INTENT_ID}"): _intent(),
        })
        result = await provider.handle_webhook(_signed(_event("payment_dispute.won", {"id": "dsp_1"})))
        assert result["data"]["already_processed"] is True


class TestVerify:
    async def test_a_paid_link_sets_processing(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), _paid_responses())
        result = await provider.verify_payment({"payment_id": "kirak-ref"})
        assert result["data"]["status"] == "processing"

    async def test_an_unpaid_link_changes_nothing(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), _paid_responses(_link(status="unpaid")))
        result = await provider.verify_payment({"payment_id": "kirak-ref"})
        assert (result["data"]["status"], result["data"]["outcome"]) == ("pending", "not_paid")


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
    def test_a_signed_link_paid_completes_through_the_route(self, fake_crud, payment_fixture):
        fixture = payment_fixture("airwallex", "payment_link_paid")
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), _paid_responses())
        body = fixture["body"].encode()
        headers = {**fixture["headers"], **_signed(body)["headers"]}

        response = _route_client(provider).post("/payments/webhook/main", content=body, headers=headers)

        assert response.status_code == 200
        assert response.json()["data"]["event"] == "payment_completed"

    def test_a_wrong_signature_is_400(self, fake_crud, payment_fixture):
        fixture = payment_fixture("airwallex", "payment_link_paid")
        body = fixture["body"].encode()
        headers = {**fixture["headers"], **_signed(body, secret="other")["headers"]}
        response = _route_client(_gateway(_provider(fake_crud), {})).post("/payments/webhook/main", content=body, headers=headers)
        assert response.status_code == 400

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Omise provider: config, webhook signature (and event read-back without a secret),
links, verify, refunds and read-only disputes.

Only the _omise_http seam is mocked. Fixture fixtures/omise/charge_complete.json is an
event of https://docs.omise.co/api-webhooks shape (object event, key, data = the
charge), with this file's link id; Omise-Signature is computed here with SECRET.
"""
import base64
import hashlib
import hmac
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.payments.operations.webhook import neutral_event
from kirak.payments.providers.registry import create_payments_registry
from kirak.payments.services.omise import OmiseProvider
from kirak.core.http import GatewayUnavailable
from tests.test_payments.conftest import fake_http

KEY = "skey_test_kirakfixture"
RAW_SECRET = b"kirak-fixture-omise-secret-bytes"
SECRET = base64.b64encode(RAW_SECRET).decode()
TS = "1757872222"
LINK = "link_test_1"
CHARGE = "chrg_test_1"


def _provider(fake_crud=None, **overrides):
    config = {"name": "main", "secret_key": KEY, "webhook_secret": SECRET, **overrides}
    payments = SimpleNamespace(_kirak=fake_crud, logger=MagicMock()) if fake_crud is not None else None
    return OmiseProvider(config=config, payments=payments)


def _gateway(provider, responses):
    provider.calls = fake_http(provider, "_omise_http", responses)
    return provider


def _signed(event, key=RAW_SECRET, ts=TS, extra=None):
    payload = json.dumps(event).encode()
    signature = hmac.new(key, ts.encode() + b"." + payload, hashlib.sha256).hexdigest()
    if extra:
        signature = f"{extra},{signature}"
    return {"service": "main", "payload": payload, "headers": {"omise-signature": signature, "omise-signature-timestamp": ts}}


def _event(key, data, event_id="evnt_test_1"):
    return {"object": "event", "id": event_id, "key": key, "data": data}


def _row(fake_crud, **overrides):
    row = {
        "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "transaction_id": LINK, "payment_service": "main", "payment_status": "pending", "user_id": "42",
        "amount": 100000, "quantity": 1, "currency": "THB", "ipn_dump": {}, **overrides,
    }
    fake_crud.rows("transactions").append(row)
    return row


def _charge(**overrides):
    return {"object": "charge", "id": CHARGE, "link": LINK, "status": "successful", "paid": True, "amount": 100000, "currency": "thb", **overrides}


def _neutral(result):
    if result["data"].get("already_processed"):
        return None
    return neutral_event(OmiseProvider.EVENT_MAP.get(result["data"]["event_type"]))


class TestConfig:
    def test_type_resolves(self):
        assert create_payments_registry().resolve("omise") is OmiseProvider

    def test_capabilities(self):
        assert _provider().capabilities == frozenset({"dispute_read"})

    @pytest.mark.parametrize("config", [
        {"environment": "live"}, {"environment": "test", "secret_key": "skey_live"}, {"secret_key": "pkey_test_x"},
        {"webhook_secret": "not base64!"}, {"environment": "sandbox"},
    ])
    def test_bad_config_fails_early(self, config):
        with pytest.raises(ConfigurationError):
            _provider(**config)

    def test_a_live_key_in_live_mode(self):
        assert _provider(environment="live", secret_key="skey_5abc").environment == "live"

    def test_the_webhook_secret_is_optional(self):
        assert _provider(webhook_secret="")._webhook_key is None


class TestInitiate:
    async def test_stores_the_link_id_and_returns_its_uri(self, fake_crud):
        provider = _gateway(_provider(fake_crud), {("POST", "/links"): {"id": LINK, "payment_uri": "https://link.omise.co/x"}})

        result = await provider.initiate_payment({"user_id": "42", "amount": 50000, "quantity": 2, "currency": "THB", "name": "Pro", "type": "one_time"})

        body = provider.calls[0].json
        assert (body["amount"], body["currency"], body["multiple"]) == (100000, "thb", False)
        assert fake_crud.rows("transactions")[0]["transaction_id"] == LINK
        assert result["data"]["url"] == "https://link.omise.co/x"

    async def test_jpy_is_sent_in_yen(self, fake_crud):
        provider = _gateway(_provider(fake_crud), {("POST", "/links"): {"id": LINK, "payment_uri": "u"}})
        await provider.initiate_payment({"user_id": "1", "amount": 1500, "currency": "JPY", "type": "one_time"})
        assert provider.calls[0].json["amount"] == 1500

    async def test_unknown_outcome_marks_the_row_failed(self, fake_crud):
        provider = _gateway(_provider(fake_crud), {("POST", "/links"): GatewayUnavailable("OMISE", "x")})
        with pytest.raises(GatewayUnavailable):
            await provider.initiate_payment({"user_id": "1", "amount": 100, "currency": "THB", "type": "one_time"})
        assert fake_crud.rows("transactions")[0]["payment_status"] == "failed"  # The buyer never got the checkout


class TestChargeComplete:
    async def test_completes_once_after_re_reading_the_charge(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {("GET", f"/charges/{CHARGE}"): _charge()})

        result = await provider.handle_webhook(_signed(_event("charge.complete", _charge())))
        again = await provider.handle_webhook(_signed(_event("charge.complete", _charge(), event_id="evnt_test_2")))

        assert _neutral(result) == "payment_completed"
        assert (result["data"]["amount"], result["data"]["currency"]) == (100000, "THB")
        assert fake_crud.rows("transactions")[0]["ipn_dump"]["omise_charge_id"] == CHARGE
        assert again["data"]["already_processed"] is True

    async def test_a_failed_charge_keeps_the_link_open(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {("GET", f"/charges/{CHARGE}"): _charge(status="failed", paid=False)})
        result = await provider.handle_webhook(_signed(_event("charge.complete", _charge())))
        assert _neutral(result) is None
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    @pytest.mark.parametrize("change", [{"paid": False}, {"currency": "jpy"}, {"amount": 99999}])
    async def test_a_mismatch_writes_nothing(self, fake_crud, change):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {("GET", f"/charges/{CHARGE}"): _charge(**change)})
        result = await provider.handle_webhook(_signed(_event("charge.complete", _charge())))
        assert _neutral(result) is None
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_a_forged_body_is_checked_against_the_re_read_charge(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {("GET", f"/charges/{CHARGE}"): _charge(link="link_other")})
        result = await provider.handle_webhook(_signed(_event("charge.complete", _charge())))
        assert result["data"]["already_processed"] is True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_a_foreign_link_writes_nothing(self, fake_crud):
        _row(fake_crud, payment_service="other")
        provider = _gateway(_provider(fake_crud), {("GET", f"/charges/{CHARGE}"): _charge()})
        result = await provider.handle_webhook(_signed(_event("charge.complete", _charge())))
        assert result["data"]["already_processed"] is True


class TestSignature:
    async def test_either_signature_of_a_rotation_is_accepted(self, fake_crud):
        provider = _gateway(_provider(fake_crud), {})
        result = await provider.handle_webhook(_signed(_event("customer.create", {"id": "cust_1"}), extra="0" * 64))
        assert result["data"]["event_type"] == "customer.create"

    @pytest.mark.parametrize("key", [b"other", RAW_SECRET + b"x"])
    async def test_a_wrong_signature_is_400(self, fake_crud, key):
        with pytest.raises(KirakException) as exc:
            await _gateway(_provider(fake_crud), {}).handle_webhook(_signed(_event("charge.complete", _charge()), key=key))
        assert (exc.value.code, exc.value.status_code) == ("INVALID_WEBHOOK_SIGNATURE", 400)

    async def test_a_non_ascii_signature_is_400(self, fake_crud):
        params = _signed(_event("charge.complete", _charge()))
        params["headers"]["omise-signature"] = chr(233) * 64
        with pytest.raises(KirakException) as exc:
            await _provider(fake_crud).handle_webhook(params)
        assert exc.value.code == "INVALID_WEBHOOK_SIGNATURE"

    async def test_missing_headers_are_400(self, fake_crud):
        params = _signed(_event("charge.complete", _charge()))
        params["headers"] = {}
        with pytest.raises(KirakException) as exc:
            await _provider(fake_crud).handle_webhook(params)
        assert exc.value.code == "MISSING_WEBHOOK_SIGNATURE"

    async def test_without_a_secret_the_event_is_read_back(self, fake_crud):
        _row(fake_crud)
        event = _event("charge.complete", _charge())
        provider = _gateway(_provider(fake_crud, webhook_secret=""), {
            ("GET", "/events/evnt_test_1"): event, ("GET", f"/charges/{CHARGE}"): _charge(),
        })
        result = await provider.handle_webhook({"service": "main", "payload": json.dumps(event).encode(), "headers": {}})
        assert _neutral(result) == "payment_completed"

    async def test_without_a_secret_an_unknown_event_is_400(self, fake_crud):
        provider = _gateway(_provider(fake_crud, webhook_secret=""), {("GET", "/events/evnt_test_1"): None})
        with pytest.raises(KirakException) as exc:
            await provider.handle_webhook({"service": "main", "payload": json.dumps(_event("charge.complete", _charge())).encode()})
        assert exc.value.code == "INVALID_WEBHOOK_SIGNATURE"

    async def test_without_a_secret_a_changed_object_is_400(self, fake_crud):
        provider = _gateway(_provider(fake_crud, webhook_secret=""), {
            ("GET", "/events/evnt_test_1"): _event("charge.complete", _charge(id="chrg_other")),
        })
        with pytest.raises(KirakException):
            await provider.handle_webhook({"service": "main", "payload": json.dumps(_event("charge.complete", _charge())).encode()})


class TestVerify:
    async def test_a_successful_link_charge_completes_the_row(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {
            ("GET", f"/links/{LINK}"): {"id": LINK, "charges": {"data": [{"id": CHARGE, "status": "successful"}]}},
            ("GET", f"/charges/{CHARGE}"): _charge(),
        })
        result = await provider.verify_payment({"payment_id": LINK})
        assert result["data"]["status"] == "completed"

    async def test_the_webhook_after_verify_reports_the_completion_once(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {
            ("GET", f"/links/{LINK}"): {"id": LINK, "charges": {"data": [{"id": CHARGE, "status": "successful"}]}},
            ("GET", f"/charges/{CHARGE}"): _charge(),
        })
        await provider.verify_payment({"payment_id": LINK})

        first = await provider.handle_webhook(_signed(_event("charge.complete", _charge())))
        again = await provider.handle_webhook(_signed(_event("charge.complete", _charge(), event_id="evnt_test_2")))

        assert _neutral(first) == "payment_completed"
        assert (first["data"]["amount"], first["data"]["currency"]) == (100000, "THB")
        assert again["data"]["already_processed"] is True

    async def test_a_webhook_completion_is_not_reported_again(self, fake_crud):
        _row(fake_crud, payment_status="completed", ipn_dump={"omise_charge_id": CHARGE})
        provider = _gateway(_provider(fake_crud), {("GET", f"/charges/{CHARGE}"): _charge()})
        result = await provider.handle_webhook(_signed(_event("charge.complete", _charge())))
        assert result["data"]["already_processed"] is True

    async def test_an_unpaid_link_changes_nothing(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {("GET", f"/links/{LINK}"): {"id": LINK, "charges": {"data": []}}})
        result = await provider.verify_payment({"payment_id": LINK})
        assert (result["data"]["status"], result["data"]["outcome"]) == ("pending", "not_paid")


class TestRefunds:
    def _completed(self, fake_crud):
        return _row(fake_crud, payment_status="completed", ipn_dump={"omise_charge_id": CHARGE})

    async def test_a_refund_is_recorded_at_once(self, fake_crud):
        self._completed(fake_crud)
        provider = _gateway(_provider(fake_crud), {("POST", f"/charges/{CHARGE}/refunds"): {"id": "rfnd_1", "amount": 40000}})

        result = await provider.refund_payment({"payment_id": LINK, "amount": 40000})

        assert provider.calls[0].json["amount"] == 40000
        assert result["data"]["payment_status"] == "partially_refunded"

    async def test_the_refund_webhook_records_once(self, fake_crud):
        self._completed(fake_crud)
        provider = _gateway(_provider(fake_crud), {
            ("GET", f"/charges/{CHARGE}"): _charge(),
            ("GET", f"/charges/{CHARGE}/refunds/rfnd_1"): {"id": "rfnd_1", "amount": 100000, "charge": CHARGE},
        })
        result = await provider.handle_webhook(_signed(_event("refund.create", {"id": "rfnd_1", "charge": CHARGE})))
        again = await provider.handle_webhook(_signed(_event("refund.create", {"id": "rfnd_1", "charge": CHARGE}, event_id="evnt_2")))
        assert _neutral(result) == "refund_completed"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "refunded"
        assert again["data"]["already_processed"] is True

    async def test_a_full_refund_without_amount(self, fake_crud):
        self._completed(fake_crud)
        provider = _gateway(_provider(fake_crud), {("POST", f"/charges/{CHARGE}/refunds"): {"id": "rfnd_1", "amount": 100000}})
        result = await provider.refund_payment({"payment_id": LINK})
        assert provider.calls[0].json["amount"] == 100000
        assert result["data"]["payment_status"] == "refunded"

    async def test_a_refund_before_completion_is_409(self, fake_crud):
        _row(fake_crud)
        with pytest.raises(KirakException) as exc:
            await _gateway(_provider(fake_crud), {}).refund_payment({"payment_id": LINK})
        assert exc.value.status_code == 409


class TestDisputes:
    async def test_a_dispute_is_reported_for_the_completing_charge(self, fake_crud):
        _row(fake_crud, payment_status="completed", ipn_dump={"omise_charge_id": CHARGE})
        provider = _gateway(_provider(fake_crud), {
            ("GET", "/disputes/dspt_1"): {"id": "dspt_1", "status": "open", "charge": CHARGE, "amount": 100000, "currency": "thb"},
            ("GET", f"/charges/{CHARGE}"): _charge(),
        })
        result = await provider.handle_webhook(_signed(_event("dispute.create", {"id": "dspt_1"})))
        assert _neutral(result) == "dispute_created"
        assert result["data"]["amount"] == 100000

    async def test_get_dispute(self, fake_crud):
        provider = _gateway(_provider(fake_crud), {("GET", "/disputes/dspt_1"): {"id": "dspt_1", "status": "open"}})
        assert (await provider.get_dispute({"dispute_id": "dspt_1"}))["data"]["status"] == "open"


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
    def test_a_signed_charge_complete_completes_through_the_route(self, fake_crud, payment_fixture):
        fixture = payment_fixture("omise", "charge_complete")
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {("GET", f"/charges/{CHARGE}"): _charge()})
        body = fixture["body"].encode()
        signature = hmac.new(RAW_SECRET, TS.encode() + b"." + body, hashlib.sha256).hexdigest()
        headers = {**fixture["headers"], "omise-signature": signature, "omise-signature-timestamp": TS}

        response = _route_client(provider).post("/payments/webhook/main", content=body, headers=headers)

        assert response.status_code == 200
        assert response.json()["data"]["event"] == "payment_completed"

    def test_a_wrong_signature_is_400(self, fake_crud, payment_fixture):
        fixture = payment_fixture("omise", "charge_complete")
        headers = {**fixture["headers"], "omise-signature": "0" * 64, "omise-signature-timestamp": TS}
        response = _route_client(_gateway(_provider(fake_crud), {})).post(
            "/payments/webhook/main", content=fixture["body"].encode(), headers=headers,
        )
        assert response.status_code == 400

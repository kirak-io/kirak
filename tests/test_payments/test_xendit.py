# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Xendit provider: config, x-callback-token, invoices, verify and refunds.

Only the _xendit_http seam is mocked. Fixture fixtures/xendit/invoice_paid.json is the
invoice callback of the official SDK docs (InvoiceCallback fields,
github.com/xendit/xendit-php docs/Invoice/InvoiceCallback.md, fetched 2026-09-25) with
this file's external_id; x-callback-token is TOKEN.
"""
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.payments.operations.webhook import neutral_event
from kirak.payments.providers.registry import create_payments_registry
from kirak.payments.services.xendit import XenditProvider
from kirak.core.http import GatewayUnavailable
from tests.test_payments.conftest import fake_http

KEY = "xnd_development_kirakfixture"
TOKEN = "kirak-fixture-callback-token"
INVOICE_ID = "579c8d61f23fa4ca35e52da4"


def _provider(fake_crud=None, **overrides):
    config = {"name": "main", "secret_key": KEY, "callback_token": TOKEN, "success_url": "https://shop.example/paid", **overrides}
    payments = SimpleNamespace(_kirak=fake_crud, logger=MagicMock()) if fake_crud is not None else None
    return XenditProvider(config=config, payments=payments)


def _gateway(provider, responses):
    provider.calls = fake_http(provider, "_xendit_http", responses)
    return provider


def _row(fake_crud, **overrides):
    row = {
        "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "transaction_id": "kirak-ref", "payment_service": "main", "payment_status": "pending", "user_id": "42",
        "amount": 5000000, "quantity": 1, "currency": "IDR", "ipn_dump": {"xendit_invoice_id": INVOICE_ID}, **overrides,
    }
    fake_crud.rows("transactions").append(row)
    return row


def _invoice(**overrides):
    return {
        "id": INVOICE_ID, "external_id": "kirak-ref", "status": "PAID", "amount": 50000, "paid_amount": 50000,
        "currency": "IDR", "metadata": {"kirak_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "kirak_instance": "main"}, **overrides,
    }


def _callback(body=None, token=TOKEN):
    payload = json.dumps(body if body is not None else _invoice()).encode()
    return {"service": "main", "payload": payload, "headers": {"x-callback-token": token}}


def _event(result):
    if result["data"].get("already_processed"):
        return None
    return neutral_event(XenditProvider.EVENT_MAP.get(result["data"]["event_type"]))


class TestConfig:
    def test_type_resolves(self):
        assert create_payments_registry().resolve("xendit") is XenditProvider

    def test_defaults(self):
        provider = _provider()
        assert (provider.environment, provider.base_url) == ("test", "https://api.xendit.co")
        assert XenditProvider.CURRENCY_EXPONENTS == {"IDR": 0}
        assert provider.capabilities == frozenset()

    @pytest.mark.parametrize("config", [{"environment": "live"}, {"environment": "sandbox"}, {"secret_key": ""}, {"callback_token": ""}])
    def test_bad_config_fails_early(self, config):
        with pytest.raises(ConfigurationError):
            _provider(**config)


class TestInitiate:
    async def test_stores_the_reference_and_invoice_id(self, fake_crud):
        provider = _gateway(_provider(fake_crud), {("POST", "/v2/invoices"): {"id": INVOICE_ID, "invoice_url": "https://x/inv"}})

        result = await provider.initiate_payment({
            "user_id": "42", "amount": 1500000, "quantity": 2, "currency": "IDR", "name": "Pro", "type": "one_time",
            "payment_email": "a@b.c",
        })

        [row] = fake_crud.rows("transactions")
        body = provider.calls[0].json
        assert body["external_id"] == row["transaction_id"] and row["transaction_id"].startswith("kirak-")
        assert (body["amount"], body["currency"], body["payer_email"]) == (30000, "IDR", "a@b.c")
        assert body["metadata"] == {"kirak_transaction_id": str(row["id"]), "kirak_instance": "main"}
        assert row["ipn_dump"]["xendit_invoice_id"] == INVOICE_ID
        assert result["data"]["url"] == "https://x/inv"

    async def test_rupiah_with_cents_is_rejected_before_saving(self, fake_crud):
        provider = _gateway(_provider(fake_crud), {})
        with pytest.raises(KirakException) as exc:
            await provider.initiate_payment({"user_id": "1", "amount": 150050, "currency": "IDR", "type": "one_time"})
        assert exc.value.code == "AMOUNT_NOT_REPRESENTABLE"
        assert fake_crud.rows("transactions") == []

    async def test_php_keeps_two_decimals(self, fake_crud):
        provider = _gateway(_provider(fake_crud), {("POST", "/v2/invoices"): {"id": "i", "invoice_url": "u"}})
        await provider.initiate_payment({"user_id": "1", "amount": 12345, "currency": "PHP", "type": "one_time"})
        assert provider.calls[0].json["amount"] == 123.45

    async def test_unknown_outcome_marks_the_row_failed(self, fake_crud):
        provider = _gateway(_provider(fake_crud), {("POST", "/v2/invoices"): GatewayUnavailable("XENDIT", "x")})
        with pytest.raises(GatewayUnavailable):
            await provider.initiate_payment({"user_id": "1", "amount": 100000, "currency": "IDR", "type": "one_time"})
        assert fake_crud.rows("transactions")[0]["payment_status"] == "failed"  # The buyer never got the checkout

    async def test_subscriptions_are_not_supported(self, fake_crud):
        from kirak.payments.operations.initiate_payment import _initiate_payment

        provider = _gateway(_provider(fake_crud), {})
        module = SimpleNamespace(_get_provider=lambda name=None: provider, _logger=MagicMock(), _kirak=fake_crud, require_auth=False)
        with pytest.raises(KirakException) as exc:
            await _initiate_payment(module, "transactions", {
                "user_id": "42", "amount": 100000, "currency": "IDR", "name": "Plan", "type": "subscription",
                "subscription_plan_id": "p",
            })
        assert exc.value.status_code == 501


class TestCallback:
    async def test_a_paid_invoice_completes_once_after_re_read(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {("GET", f"/v2/invoices/{INVOICE_ID}"): _invoice()})

        result = await provider.handle_webhook(_callback())
        again = await provider.handle_webhook(_callback(_invoice(status="SETTLED")))

        assert _event(result) == "payment_completed"
        assert (result["data"]["amount"], result["data"]["currency"]) == (5000000, "IDR")
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"
        assert again["data"]["already_processed"] is True

    async def test_a_forged_paid_body_does_not_complete(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {("GET", f"/v2/invoices/{INVOICE_ID}"): _invoice(status="PENDING")})
        result = await provider.handle_webhook(_callback())
        assert _event(result) is None
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    @pytest.mark.parametrize("change", [
        {"paid_amount": 49999, "amount": 49999}, {"currency": "PHP"}, {"external_id": "kirak-other"},
        {"metadata": {"kirak_instance": "other"}},
    ])
    async def test_a_mismatch_writes_nothing(self, fake_crud, change):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {("GET", f"/v2/invoices/{INVOICE_ID}"): _invoice(**change)})
        result = await provider.handle_webhook(_callback())
        assert _event(result) is None
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_a_callback_for_another_invoice_of_the_reference_is_not_trusted(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {})
        result = await provider.handle_webhook(_callback(_invoice(id="other")))
        assert _event(result) is None
        assert provider.calls == []

    async def test_an_expired_invoice_fails_the_row_once(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {("GET", f"/v2/invoices/{INVOICE_ID}"): _invoice(status="EXPIRED")})

        result = await provider.handle_webhook(_callback(_invoice(status="EXPIRED")))
        again = await provider.handle_webhook(_callback(_invoice(status="EXPIRED", updated="later")))

        assert _event(result) == "payment_failed"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "failed"
        assert again["data"]["already_processed"] is True

    async def test_a_foreign_reference_writes_nothing(self, fake_crud):
        _row(fake_crud, payment_service="other")
        provider = _gateway(_provider(fake_crud), {})
        result = await provider.handle_webhook(_callback())
        assert result["data"]["already_processed"] is True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    @pytest.mark.parametrize("token", ["wrong", chr(233) * 8])
    async def test_a_wrong_token_is_400(self, fake_crud, token):
        with pytest.raises(KirakException) as exc:
            await _gateway(_provider(fake_crud), {}).handle_webhook(_callback(token=token))
        assert (exc.value.code, exc.value.status_code) == ("INVALID_WEBHOOK_SIGNATURE", 400)

    async def test_a_missing_token_is_400(self, fake_crud):
        params = _callback()
        params["headers"] = {}
        with pytest.raises(KirakException) as exc:
            await _provider(fake_crud).handle_webhook(params)
        assert exc.value.code == "MISSING_WEBHOOK_SIGNATURE"

    async def test_an_unknown_outcome_fails_the_webhook(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {("GET", f"/v2/invoices/{INVOICE_ID}"): GatewayUnavailable("XENDIT", "x")})
        with pytest.raises(KirakException):
            await provider.handle_webhook(_callback())
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"
        assert fake_crud.rows("webhook_events") == []

    async def test_deliveries_are_deduplicated_on_the_body_hash(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {("GET", f"/v2/invoices/{INVOICE_ID}"): _invoice()})
        params = _callback()
        await provider.handle_webhook(params)
        again = await provider.handle_webhook(params)
        assert again["data"]["already_processed"] is True
        assert fake_crud.rows("webhook_events")[0]["event_key"] == "xendit:main:" + hashlib.sha256(params["payload"]).hexdigest()


class TestVerify:
    async def test_paid_sets_processing_and_expired_fails(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {("GET", f"/v2/invoices/{INVOICE_ID}"): [_invoice(), _invoice(status="EXPIRED")]})
        first = await provider.verify_payment({"payment_id": "kirak-ref"})
        assert first["data"]["status"] == "processing"
        fake_crud.rows("transactions")[0]["payment_status"] = "pending"
        second = await provider.verify_payment({"payment_id": "kirak-ref"})
        assert second["data"]["status"] == "failed"


class TestRefunds:
    async def test_a_succeeded_refund_is_recorded(self, fake_crud):
        _row(fake_crud, payment_status="completed")
        provider = _gateway(_provider(fake_crud), {("POST", "/refunds"): {"id": "rfd-1", "status": "SUCCEEDED", "amount": 20000}})

        result = await provider.refund_payment({"payment_id": "kirak-ref", "amount": 2000000})

        call = provider.calls[0]
        assert call.json == {"invoice_id": INVOICE_ID, "currency": "IDR", "reason": "REQUESTED_BY_CUSTOMER", "amount": 20000}
        assert len(call.headers["Idempotency-key"]) == 36
        assert result["data"]["payment_status"] == "partially_refunded"

    async def test_a_retried_refund_reuses_its_key(self, fake_crud):
        _row(fake_crud, payment_status="completed")
        provider = _gateway(_provider(fake_crud), {("POST", "/refunds"): {"id": "rfd-1", "status": "PENDING", "amount": 20000}})

        for key in ("r1", "r1", "r2"):
            await provider.refund_payment({"payment_id": "kirak-ref", "amount": 2000000, "idempotency_key": key})

        keys = [call.headers["Idempotency-key"] for call in provider.calls]
        assert keys[0] == keys[1] != keys[2]
        assert keys[0].startswith("kirak-")

    async def test_a_pending_refund_is_recorded_by_the_webhook(self, fake_crud):
        _row(fake_crud, payment_status="completed")
        provider = _gateway(_provider(fake_crud), {
            ("POST", "/refunds"): {"id": "rfd-1", "status": "PENDING", "amount": 50000},
            ("GET", "/refunds/rfd-1"): {"id": "rfd-1", "status": "SUCCEEDED", "amount": 50000, "invoice_id": INVOICE_ID, "currency": "IDR"},
            ("GET", f"/v2/invoices/{INVOICE_ID}"): _invoice(),
        })

        await provider.refund_payment({"payment_id": "kirak-ref"})
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"
        body = {"event": "refund.succeeded", "data": {"id": "rfd-1", "invoice_id": INVOICE_ID}}
        result = await provider.handle_webhook(_callback(body))
        again = await provider.handle_webhook(_callback({**body, "created": "x"}))

        assert _event(result) == "refund_completed"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "refunded"
        assert again["data"]["already_processed"] is True

    async def test_a_refund_of_another_instances_invoice_is_foreign(self, fake_crud):
        _row(fake_crud, payment_status="completed", ipn_dump={"xendit_invoice_id": "another"})
        provider = _gateway(_provider(fake_crud), {
            ("GET", "/refunds/rfd-1"): {"id": "rfd-1", "status": "SUCCEEDED", "amount": 50000, "invoice_id": INVOICE_ID},
            ("GET", f"/v2/invoices/{INVOICE_ID}"): _invoice(),
        })
        result = await provider.handle_webhook(_callback({"event": "refund.succeeded", "data": {"id": "rfd-1"}}))
        assert result["data"]["already_processed"] is True

    async def test_a_refund_before_completion_is_409(self, fake_crud):
        _row(fake_crud)
        with pytest.raises(KirakException) as exc:
            await _gateway(_provider(fake_crud), {}).refund_payment({"payment_id": "kirak-ref"})
        assert exc.value.status_code == 409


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
    def test_a_paid_callback_completes_through_the_route(self, fake_crud, payment_fixture):
        fixture = payment_fixture("xendit", "invoice_paid")
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {("GET", f"/v2/invoices/{INVOICE_ID}"): json.loads(fixture["body"])})

        response = _route_client(provider).post("/payments/webhook/main", content=fixture["body"].encode(), headers=fixture["headers"])

        assert response.status_code == 200
        assert response.json()["data"]["event"] == "payment_completed"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    def test_a_wrong_token_is_400(self, fake_crud, payment_fixture):
        fixture = payment_fixture("xendit", "invoice_paid")
        provider = _gateway(_provider(fake_crud, callback_token="other"), {})
        response = _route_client(provider).post("/payments/webhook/main", content=fixture["body"].encode(), headers=fixture["headers"])
        assert response.status_code == 400
        assert provider.calls == []

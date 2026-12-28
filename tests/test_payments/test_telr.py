# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Telr provider: config, order create/check, transaction advice (tran_check) and
3-decimal currencies.

Only the _telr_http seam is mocked. Advices carry the fields of
https://docs.telr.com/reference/webhook (fetched 2026-09-25); tran_check is computed
here with ADVICE_SECRET.
"""
import hashlib
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import urlencode

import pytest

from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.payments.operations.webhook import neutral_event
from kirak.payments.providers.registry import create_payments_registry
from kirak.payments.services.telr import CHECK_FIELDS, TelrProvider
from kirak.core.http import GatewayUnavailable

ADVICE_SECRET = "kirak-fixture-advice-secret"
STORE = "15996"
CART = "kirak-ref"
ORDER_REF = "3B84FA85ADA9CF8124FB1DE4F2AF6182"


def _provider(fake_crud=None, **overrides):
    config = {
        "name": "main", "store_id": STORE, "auth_key": "authkey", "advice_secret": ADVICE_SECRET,
        "success_url": "https://shop.example/paid", **overrides,
    }
    payments = SimpleNamespace(_kirak=fake_crud, logger=MagicMock()) if fake_crud is not None else None
    return TelrProvider(config=config, payments=payments)


def _gateway(provider, responses):
    provider.calls = []

    async def http(body):
        provider.calls.append(body)
        value = responses[body["method"]]
        if isinstance(value, list):
            value = value.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    provider._telr_http = http
    return provider


def _row(fake_crud, **overrides):
    row = {
        "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "transaction_id": CART, "payment_service": "main", "payment_status": "pending", "user_id": "42",
        "amount": 1500, "quantity": 1, "currency": "KWD", "ipn_dump": {"telr_order_ref": ORDER_REF}, **overrides,
    }
    fake_crud.rows("transactions").append(row)
    return row


def _order(code=3, text="Paid", **overrides):
    return {"order": {
        "ref": ORDER_REF, "cartid": CART, "amount": "1.500", "currency": "KWD", "status": {"code": code, "text": text},
        "transaction": {"ref": "040029158825", "status": "A"}, **overrides,
    }}


def _advice(secret=ADVICE_SECRET, **fields):
    advice = {
        "tran_store": STORE, "tran_type": "sale", "tran_class": "ecom", "tran_test": "1", "tran_ref": "040029158825",
        "tran_prevref": "", "tran_firstref": "", "tran_currency": "KWD", "tran_amount": "1.500", "tran_cartid": CART,
        "tran_desc": "Pro", "tran_status": "A", "tran_authcode": "123456", "tran_authmessage": "Authorised", **fields,
    }
    signed = ":".join([secret] + [advice.get(f, "") for f in CHECK_FIELDS])
    advice["tran_check"] = hashlib.sha1(signed.encode()).hexdigest()
    return {"service": "main", "payload": urlencode(advice).encode(), "headers": {"content-type": "application/x-www-form-urlencoded"}}


def _neutral(result):
    if result["data"].get("already_processed"):
        return None
    return neutral_event(TelrProvider.EVENT_MAP.get(result["data"]["event_type"]))


class TestConfig:
    def test_type_resolves(self):
        assert create_payments_registry().resolve("telr") is TelrProvider

    @pytest.mark.parametrize("config", [
        {"store_id": "abc"}, {"success_url": "/paid"}, {"environment": "sandbox"}, {"auth_key": ""}, {"advice_secret": ""},
    ])
    def test_bad_config_fails_early(self, config):
        with pytest.raises(ConfigurationError):
            _provider(**config)

    def test_no_optional_capability(self):
        assert _provider().capabilities == frozenset()


class TestInitiate:
    async def test_creates_an_order_with_the_cart_id(self, fake_crud):
        provider = _gateway(_provider(fake_crud), {"create": {"order": {"ref": ORDER_REF, "url": "https://secure.telr.com/x"}}})

        result = await provider.initiate_payment({"user_id": "42", "amount": 1500, "currency": "KWD", "name": "Pro", "type": "one_time"})

        body = provider.calls[0]
        [row] = fake_crud.rows("transactions")
        assert body["order"]["cartid"] == row["transaction_id"] and row["transaction_id"].startswith("kirak-")
        assert (body["order"]["amount"], body["order"]["currency"], body["order"]["test"]) == ("1.500", "KWD", 1)
        assert body["return"]["authorised"] == "https://shop.example/paid"
        assert row["ipn_dump"]["telr_order_ref"] == ORDER_REF
        assert result["data"]["url"] == "https://secure.telr.com/x"

    @pytest.mark.parametrize("currency, amount, sent", [("BHD", 12345, "12.345"), ("OMR", 1000, "1.000"), ("JOD", 1, "0.001"), ("AED", 950, "9.50")])
    async def test_decimal_places_per_currency(self, fake_crud, currency, amount, sent):
        provider = _gateway(_provider(fake_crud), {"create": {"order": {"ref": "r", "url": "u"}}})
        await provider.initiate_payment({"user_id": "1", "amount": amount, "currency": currency, "type": "one_time"})
        assert provider.calls[0]["order"]["amount"] == sent

    async def test_a_refused_order_fails_the_row(self, fake_crud):
        provider = _gateway(_provider(fake_crud), {"create": {"error": {"message": "E56:Duplicate transaction", "note": "x"}}})
        with pytest.raises(KirakException) as exc:
            await provider.initiate_payment({"user_id": "1", "amount": 100, "currency": "AED", "type": "one_time"})
        assert exc.value.code == "TELR_ERROR"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "failed"

    @pytest.mark.parametrize("create", [GatewayUnavailable("TELR", "x"), {"order": {"ref": "", "url": ""}}])
    async def test_unknown_outcome_fails_the_row(self, fake_crud, create):
        """A timeout, 5xx or 429 (or an order without ref or url) marks the row FAILED, as the
        other providers do: the buyer never got a checkout, so it must not stay PENDING."""
        provider = _gateway(_provider(fake_crud), {"create": create})
        with pytest.raises(GatewayUnavailable):
            await provider.initiate_payment({"user_id": "1", "amount": 100, "currency": "AED", "type": "one_time"})
        assert fake_crud.rows("transactions")[0]["payment_status"] == "failed"

    async def test_a_failed_row_is_still_completed_by_a_paid_advice(self, fake_crud):
        """FAILED is not settled: if Telr made the order after all and the buyer paid, the advice completes it."""
        _row(fake_crud, payment_status="failed")
        provider = _gateway(_provider(fake_crud), {"check": _order()})
        assert _neutral(await provider.handle_webhook(_advice())) == "payment_completed"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_refunds_are_not_supported(self, fake_crud):
        with pytest.raises(KirakException) as exc:
            await _provider(fake_crud).refund_payment({"payment_id": CART})
        assert exc.value.status_code == 501


class TestVerify:
    async def test_a_paid_order_completes_once(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {"check": _order()})

        result = await provider.verify_payment({"payment_id": CART})
        again = await provider.verify_payment({"payment_id": CART})

        assert result["data"]["status"] == "completed"
        assert fake_crud.rows("transactions")[0]["ipn_dump"]["telr_tran_ref"] == "040029158825"
        assert again["data"]["status"] == "completed"

    @pytest.mark.parametrize("change", [
        {"amount": "1.499"}, {"currency": "AED"}, {"cartid": "kirak-other"}, {"transaction": {"ref": "t", "status": "D"}},
    ])
    async def test_a_mismatch_writes_nothing(self, fake_crud, change):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {"check": _order(**change)})
        result = await provider.verify_payment({"payment_id": CART})
        assert result["data"]["status"] == "pending"

    @pytest.mark.parametrize("code, text", [(-1, "Expired"), (-2, "Cancelled")])
    async def test_an_ended_order_fails_the_row(self, fake_crud, code, text):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {"check": _order(code=code, text=text)})
        result = await provider.verify_payment({"payment_id": CART})
        assert result["data"]["status"] == "failed"

    async def test_a_pending_order_changes_nothing(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {"check": _order(code=1, text="Pending")})
        assert (await provider.verify_payment({"payment_id": CART}))["data"]["status"] == "pending"


class TestAdvice:
    async def test_a_sale_advice_checks_the_order_and_completes_once(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {"check": _order()})

        result = await provider.handle_webhook(_advice())
        again = await provider.handle_webhook(_advice())

        assert _neutral(result) == "payment_completed"
        assert (result["data"]["amount"], result["data"]["currency"]) == (1500, "KWD")
        assert again["data"]["already_processed"] is True

    async def test_a_signed_sale_advice_is_not_trusted_without_a_paid_check(self, fake_crud):
        """Not paid yet: a 500, so Telr sends the advice again; the retry completes it."""
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {"check": [_order(code=1, text="Pending"), _order()]})

        with pytest.raises(KirakException) as exc:
            await provider.handle_webhook(_advice())
        assert exc.value.status_code == 500
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"
        retried = await provider.handle_webhook(_advice())

        assert _neutral(retried) == "payment_completed"

    async def test_a_paid_order_that_does_not_match_is_acknowledged(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {"check": _order(amount="1.499")})
        result = await provider.handle_webhook(_advice())
        assert _neutral(result) is None
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_the_advice_after_verify_reports_the_completion_once(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {"check": _order()})
        await provider.verify_payment({"payment_id": CART})

        first = await provider.handle_webhook(_advice())
        again = await provider.handle_webhook(_advice(tran_authcode="654321"))

        assert _neutral(first) == "payment_completed"
        assert (first["data"]["amount"], first["data"]["currency"]) == (1500, "KWD")
        assert again["data"]["already_processed"] is True

    @pytest.mark.parametrize("params", [
        lambda: _advice(secret="other"), lambda: _advice(tran_store="1"),
    ])
    async def test_a_bad_advice_is_400(self, fake_crud, params):
        with pytest.raises(KirakException) as exc:
            await _gateway(_provider(fake_crud), {}).handle_webhook(params())
        assert exc.value.code == "INVALID_WEBHOOK_SIGNATURE"

    async def test_a_tampered_amount_is_400(self, fake_crud):
        params = _advice()
        params["payload"] = params["payload"].replace(b"tran_amount=1.500", b"tran_amount=9.500")
        with pytest.raises(KirakException) as exc:
            await _gateway(_provider(fake_crud), {}).handle_webhook(params)
        assert exc.value.code == "INVALID_WEBHOOK_SIGNATURE"

    async def test_a_missing_check_is_400(self, fake_crud):
        params = {"service": "main", "payload": urlencode({"tran_store": STORE}).encode()}
        with pytest.raises(KirakException) as exc:
            await _provider(fake_crud).handle_webhook(params)
        assert exc.value.code == "MISSING_WEBHOOK_SIGNATURE"

    async def test_a_foreign_cart_writes_nothing(self, fake_crud):
        _row(fake_crud, payment_service="other")
        result = await _gateway(_provider(fake_crud), {}).handle_webhook(_advice())
        assert result["data"]["already_processed"] is True

    async def test_a_refund_advice_of_the_completing_transaction_is_recorded_once(self, fake_crud):
        _row(fake_crud, payment_status="completed", ipn_dump={"telr_order_ref": ORDER_REF, "telr_tran_ref": "040029158825"})
        provider = _gateway(_provider(fake_crud), {})
        refund = dict(tran_type="refund", tran_ref="040029158900", tran_prevref="040029158825", tran_amount="0.500")

        result = await provider.handle_webhook(_advice(**refund))
        again = await provider.handle_webhook(_advice(**refund))

        assert _neutral(result) == "refund_completed"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "partially_refunded"
        assert result["data"]["amount"] == 500
        assert again["data"]["already_processed"] is True

    async def test_a_refund_of_another_transaction_is_ignored(self, fake_crud):
        _row(fake_crud, payment_status="completed", ipn_dump={"telr_tran_ref": "040029158825"})
        result = await _gateway(_provider(fake_crud), {}).handle_webhook(
            _advice(tran_type="refund", tran_ref="x1", tran_prevref="other", tran_amount="1.500"),
        )
        assert result["data"]["already_processed"] is True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_a_declined_advice_changes_nothing(self, fake_crud):
        _row(fake_crud)
        result = await _gateway(_provider(fake_crud), {}).handle_webhook(_advice(tran_status="D"))
        assert _neutral(result) is None
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"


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
    def test_a_signed_advice_completes_through_the_route(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {"check": _order()})
        params = _advice()

        response = _route_client(provider).post("/payments/webhook/main", content=params["payload"], headers=params["headers"])

        assert response.status_code == 200
        assert response.json()["data"]["event"] == "payment_completed"

    def test_a_wrong_check_is_400(self, fake_crud):
        params = _advice(secret="other")
        response = _route_client(_gateway(_provider(fake_crud), {})).post("/payments/webhook/main", content=params["payload"], headers=params["headers"])
        assert response.status_code == 400

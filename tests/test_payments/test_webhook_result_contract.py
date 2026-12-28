# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Webhook results have the same shape for every provider.

A handler reports its outcome with {"success": ...}. The result the provider returns
carries no "success" flag (the envelope says status "success"; a failed handler raises),
and always names the event so Payments can pick the hook.

PayPal, Paddle, Paystack, Flutterwave and Mercado Pago are driven through real
verification with only the seam mocked (_paypal_http answers the verify-webhook-signature
postback; Paddle's, Paystack's and Mercado Pago's HMACs are computed here, Flutterwave's
verif-hash is the configured secret hash; _paystack_http, _flutterwave_http and
_mercadopago_http answer the re-read). Their fixtures:
fixtures/paypal/payment_capture_completed.json, fixtures/paddle/transaction_completed.json,
fixtures/paystack/charge_success.json, fixtures/flutterwave/charge_completed.json and
fixtures/mercadopago/payment_notification.json (sources in test_paypal_webhook.py,
test_paddle_webhook.py, test_paystack_webhook.py, test_flutterwave_webhook.py and
test_mercadopago.py).
"""
import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from kirak.core.exceptions import KirakException
from tests.test_payments.conftest import FakeCrud

EVENT = {"type": "some.event", "data": {"object": {}}}
CONNECT_SECRET = "whsec_connect_contract"
PADDLE_SECRET = "pdl_ntfset_secret"
PAYSTACK_SECRET = "sk_test_kirakfixturesecret"
FLUTTERWAVE_HASH = "kirak-fixture-secret-hash"
MERCADOPAGO_SECRET = "kirak-fixture-webhook-secret"
MERCADOPAGO_DATA_ID = "999999999"
XENDIT_TOKEN = "kirak-fixture-callback-token"
AIRWALLEX_SECRET = "kirak-fixture-airwallex-secret"
OMISE_RAW_SECRET = b"kirak-fixture-omise-secret-bytes"
TELR_SECRET = "kirak-fixture-advice-secret"
PAYPAL_HEADERS = {
    "paypal-auth-algo": "SHA256withRSA", "paypal-cert-url": "https://api.sandbox.paypal.com/v1/notifications/certs/C",
    "paypal-transmission-id": "t-1", "paypal-transmission-sig": "sig", "paypal-transmission-time": "2024-05-16T05:19:23Z",
}


def _stripe():
    from kirak.payments.services.stripe import StripeProvider
    provider = StripeProvider(config={"secret_key": "sk_test_x"})
    provider._verify_webhook = AsyncMock(return_value={"event": EVENT})
    provider._dispatch_event = AsyncMock()
    return provider, provider._dispatch_event, None


def _connect():
    from kirak.payments.services.stripe_connect import StripeConnectProvider
    provider = StripeConnectProvider(config={"secret_key": "sk_test_x", "webhook_secret": CONNECT_SECRET})
    provider._dispatch_connect_event = AsyncMock()
    return provider, provider._dispatch_connect_event, None


def _connect_params(body: bytes) -> dict:
    timestamp = int(time.time())
    digest = hmac.new(CONNECT_SECRET.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    return {"payload": body, "signature": f"t={timestamp},v1={digest}"}


def _razorpay():
    pytest.importorskip("razorpay")
    from kirak.payments.services.razorpay import RazorpayProvider
    # Deduplicated on the body hash (always present), so it needs a CRUD engine.
    provider = RazorpayProvider(
        config={"key_id": "k", "key_secret": "s"}, payments=SimpleNamespace(_kirak=FakeCrud(), logger=MagicMock()),
    )
    provider._verify_webhook = AsyncMock(return_value={"event": EVENT})
    provider._dispatch_event = AsyncMock()
    return provider, provider._dispatch_event, None


def _square():
    pytest.importorskip("square")
    with patch("kirak.payments.services.square.Square"):
        from kirak.payments.services.square import SquareProvider
        provider = SquareProvider(config={"access_token": "t", "location_id": "L1"})
    provider._verify_webhook = AsyncMock(return_value={"event": EVENT})
    provider._dispatch_event = AsyncMock()
    return provider, provider._dispatch_event, None


def _module(fake_crud):
    return SimpleNamespace(_kirak=fake_crud, logger=MagicMock()) if fake_crud is not None else None


def _paypal_provider(fake_crud=None, verification_status="SUCCESS"):
    from kirak.payments.services.paypal import PayPalProvider
    provider = PayPalProvider(config={
        "name": "main", "client_id": "cid", "client_secret": "csecret", "webhook_id": "WH-1",
    }, payments=_module(fake_crud))
    provider._paypal_http = AsyncMock(return_value={"verification_status": verification_status})
    return provider


def _paddle_provider(fake_crud=None):
    from kirak.payments.services.paddle import PaddleProvider
    return PaddleProvider(config={
        "name": "main", "api_key": "pdl_key", "webhook_secret": PADDLE_SECRET,
    }, payments=_module(fake_crud))


def _paystack_provider(fake_crud=None):
    from kirak.payments.services.paystack import PaystackProvider
    if fake_crud is None:
        # Paystack events have no id: every delivery reads and writes its body-hash dedup row.
        fake_crud = SimpleNamespace(
            fetch=AsyncMock(return_value={"data": []}), create=AsyncMock(return_value={"data": {}}),
        )
    return PaystackProvider(config={"name": "main", "secret_key": PAYSTACK_SECRET}, payments=_module(fake_crud))


def _flutterwave_provider(fake_crud=None):
    from kirak.payments.services.flutterwave import FlutterwaveProvider
    if fake_crud is None:
        # Flutterwave events have no id: every delivery reads and writes its body-hash dedup row.
        fake_crud = SimpleNamespace(
            fetch=AsyncMock(return_value={"data": []}), create=AsyncMock(return_value={"data": {}}),
        )
    return FlutterwaveProvider(config={
        "name": "main", "secret_key": "FLWSECK_TEST-x", "secret_hash": FLUTTERWAVE_HASH,
    }, payments=_module(fake_crud))


def _paypal():
    provider = _paypal_provider()
    provider._dispatch_event = AsyncMock()
    return provider, provider._dispatch_event, None


def _paddle():
    provider = _paddle_provider()
    provider._dispatch_event = AsyncMock()
    return provider, provider._dispatch_event, None


def _paystack():
    provider = _paystack_provider()
    provider._dispatch_event = AsyncMock()
    return provider, provider._dispatch_event, None


def _flutterwave():
    provider = _flutterwave_provider()
    provider._dispatch_event = AsyncMock()
    return provider, provider._dispatch_event, None


def _mercadopago_provider(fake_crud=None):
    from kirak.payments.services.mercadopago import MercadoPagoProvider
    if fake_crud is None:
        # Deliveries are deduplicated on the body hash: a dedup row is read and written.
        fake_crud = SimpleNamespace(
            fetch=AsyncMock(return_value={"data": []}), create=AsyncMock(return_value={"data": {}}),
        )
    return MercadoPagoProvider(config={
        "name": "main", "access_token": "TEST-x", "webhook_secret": MERCADOPAGO_SECRET,
    }, payments=_module(fake_crud))


def _mercadopago():
    provider = _mercadopago_provider()
    provider._dispatch_event = AsyncMock()
    return provider, provider._dispatch_event, None


def _mercadopago_params(body, headers=None, secret=MERCADOPAGO_SECRET, ts="1704908010"):
    headers = dict(headers or {})
    manifest = f"id:{MERCADOPAGO_DATA_ID};"
    if headers.get("x-request-id"):
        manifest += f"request-id:{headers['x-request-id']};"
    manifest += f"ts:{ts};"
    v1 = hmac.new(secret.encode("utf-8"), manifest.encode("utf-8"), hashlib.sha256).hexdigest()
    headers["x-signature"] = f"ts={ts},v1={v1}"
    return {"service": "main", "payload": body, "query": {"data.id": MERCADOPAGO_DATA_ID}, "headers": headers}


def _xendit_provider(fake_crud=None):
    from kirak.payments.services.xendit import XenditProvider
    if fake_crud is None:
        # Callbacks have no id: a body-hash dedup row is read and written.
        fake_crud = SimpleNamespace(
            fetch=AsyncMock(return_value={"data": []}), create=AsyncMock(return_value={"data": {}}),
        )
    return XenditProvider(config={
        "name": "main", "secret_key": "xnd_development_x", "callback_token": XENDIT_TOKEN,
    }, payments=_module(fake_crud))


def _xendit():
    provider = _xendit_provider()
    provider._dispatch_event = AsyncMock()
    return provider, provider._dispatch_event, None


def _airwallex_provider(fake_crud=None):
    from kirak.payments.services.airwallex import AirwallexProvider
    if fake_crud is None:
        fake_crud = SimpleNamespace(
            fetch=AsyncMock(return_value={"data": []}), create=AsyncMock(return_value={"data": {}}),
        )
    return AirwallexProvider(config={
        "name": "main", "client_id": "cid", "api_key": "key", "webhook_secret": AIRWALLEX_SECRET,
    }, payments=_module(fake_crud))


def _airwallex():
    provider = _airwallex_provider()
    provider._dispatch_event = AsyncMock()
    return provider, provider._dispatch_event, None


def _airwallex_params(body, secret=AIRWALLEX_SECRET, ts="1757872222592"):
    signature = hmac.new(secret.encode("utf-8"), ts.encode("utf-8") + body, hashlib.sha256).hexdigest()
    return {"service": "main", "payload": body, "headers": {"x-timestamp": ts, "x-signature": signature}}


def _omise_provider(fake_crud=None):
    import base64

    from kirak.payments.services.omise import OmiseProvider
    if fake_crud is None:
        fake_crud = SimpleNamespace(
            fetch=AsyncMock(return_value={"data": []}), create=AsyncMock(return_value={"data": {}}),
        )
    return OmiseProvider(config={
        "name": "main", "secret_key": "skey_test_x", "webhook_secret": base64.b64encode(OMISE_RAW_SECRET).decode(),
    }, payments=_module(fake_crud))


def _omise():
    provider = _omise_provider()
    provider._dispatch_event = AsyncMock()
    return provider, provider._dispatch_event, None


def _omise_params(body, key=OMISE_RAW_SECRET, ts="1757872222"):
    signature = hmac.new(key, ts.encode("utf-8") + b"." + body, hashlib.sha256).hexdigest()
    return {"service": "main", "payload": body, "headers": {"omise-signature": signature, "omise-signature-timestamp": ts}}


def _telr_provider(fake_crud=None, secret=TELR_SECRET):
    from kirak.payments.services.telr import TelrProvider
    if fake_crud is None:
        fake_crud = SimpleNamespace(
            fetch=AsyncMock(return_value={"data": []}), create=AsyncMock(return_value={"data": {}}),
        )
    return TelrProvider(config={
        "name": "main", "store_id": "15996", "auth_key": "authkey", "advice_secret": secret,
        "success_url": "https://shop.example/paid",
    }, payments=_module(fake_crud))


def _xendit_params(body, token=XENDIT_TOKEN):
    return {"service": "main", "payload": body, "headers": {"x-callback-token": token}}


def _flutterwave_params(body, verif_hash=FLUTTERWAVE_HASH):
    return {"service": "main", "payload": body, "signature": verif_hash, "headers": {"verif-hash": verif_hash}}


def _paystack_params(body, signature=None):
    signature = signature or hmac.new(PAYSTACK_SECRET.encode("utf-8"), body, hashlib.sha512).hexdigest()
    return {"service": "main", "payload": body, "signature": signature, "headers": {"x-paystack-signature": signature}}


def _paddle_signature(body, secret=PADDLE_SECRET, ts="1712917130"):
    h1 = hmac.new(secret.encode("utf-8"), f"{ts}:".encode("utf-8") + body, hashlib.sha256).hexdigest()
    return f"ts={ts};h1={h1}"


def _paddle_params(body, signature=None):
    signature = signature or _paddle_signature(body)
    return {"service": "main", "payload": body, "signature": signature, "headers": {"paddle-signature": signature}}


PROVIDERS = {
    "stripe": _stripe, "stripe_connect": _connect, "razorpay": _razorpay, "square": _square,
    "paypal": _paypal, "paddle": _paddle, "paystack": _paystack, "flutterwave": _flutterwave,
    "mercadopago": _mercadopago, "xendit": _xendit, "airwallex": _airwallex,
    "omise": _omise,
}
# Verified for real, so the body must carry the event. PayPal's and Paddle's have no id:
# no dedup row is read or written and no CRUD engine is needed.
SIGNED_PARAMS = {
    "paystack": lambda: _paystack_params(json.dumps({"event": EVENT["type"], "data": {}}).encode("utf-8")),
    "flutterwave": lambda: _flutterwave_params(json.dumps({"event": EVENT["type"], "data": {}}).encode("utf-8")),
    "xendit": lambda: _xendit_params(json.dumps({"event": EVENT["type"], "data": {}}).encode("utf-8")),
    "omise": lambda: _omise_params(json.dumps({"id": "evnt_1", "key": EVENT["type"], "data": {}}).encode("utf-8")),
    "airwallex": lambda: _airwallex_params(json.dumps({"id": "evt_1", "name": EVENT["type"], "data": {}}).encode("utf-8")),
    "mercadopago": lambda: _mercadopago_params(
        json.dumps({"type": EVENT["type"], "data": {"id": MERCADOPAGO_DATA_ID}}).encode("utf-8"),
    ),
    "paypal": lambda: {
        "service": "main", "payload": json.dumps({"event_type": EVENT["type"], "resource": {}}).encode("utf-8"),
        "signature": "sig", "headers": dict(PAYPAL_HEADERS),
    },
    "paddle": lambda: _paddle_params(json.dumps({"event_type": EVENT["type"], "data": {}}).encode("utf-8")),
    "stripe_connect": lambda: _connect_params(json.dumps(EVENT).encode("utf-8")),
}


async def _handle(name, dispatched):
    provider, dispatch, patcher = PROVIDERS[name]()
    dispatch.return_value = dispatched
    params = SIGNED_PARAMS[name]() if name in SIGNED_PARAMS else {"payload": b"{}", "signature": "sig"}
    if patcher is None:
        return await provider.handle_webhook(params)
    with patcher:
        return await provider.handle_webhook(params)


@pytest.mark.parametrize("name", PROVIDERS)
class TestWebhookResult:
    async def test_the_handler_success_flag_is_not_in_the_response(self, name):
        response = await _handle(name, {"success": True, "message": "handled", "transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007"})
        assert response["status"] == "success"
        assert "success" not in response["data"]
        assert response["data"]["message"] == "handled"
        assert response["data"]["transaction_id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007"

    async def test_the_event_is_named_so_the_hook_can_be_chosen(self, name):
        response = await _handle(name, {"success": True})
        assert response["data"]["event_type"] == "some.event"

    async def test_a_handler_that_reports_failure_raises(self, name):
        with pytest.raises(KirakException) as exc_info:
            await _handle(name, {"success": False, "error": "boom"})
        assert exc_info.value.code == "WEBHOOK_EVENT_PROCESSING_FAILED"
        assert exc_info.value.status_code == 500


# provider -> (fixture, gateway id a pending row holds, event type, amount in minor units, currency)
FIXTURES = {
    "paypal": ("payment_capture_completed", "9P99943869582473S", "PAYMENT.CAPTURE.COMPLETED", 50000, "USD"),
    "paddle": ("transaction_completed", "txn_01hv8wptq8987qeep44cyrewp9", "transaction.completed", 65215, "USD"),
    "paystack": ("charge_success", "qTPrJoy9Bx", "charge.success", 10000, "NGN"),
    "flutterwave": ("charge_completed", "Links-616626414629", "charge.completed", 10000, "NGN"),
    "mercadopago": ("payment_notification", "kirak-ref", "payment", 10000, "BRL"),
    "xendit": ("invoice_paid", "kirak-ref", "invoice", 5000000, "IDR"),
    "airwallex": ("payment_link_paid", "kirak-ref", "payment_link.paid", 16515, "EUR"),
    "omise": ("charge_complete", "link_test_1", "charge.complete", 100000, "THB"),
    "telr": ("advice_sale", "kirak-ref", "transaction_advice", 1500, "KWD"),
}
PENDING_ROW = {"payment_service": "main", "payment_status": "pending", "user_id": "42"}
# What the items of fixtures/paddle/transaction_completed.json bill (unit price x quantity), before its tax.
PADDLE_FIXTURE_SUBTOTAL = 59900


def _pending_row(name):
    """The pending row of the fixture's payment (Paystack and Flutterwave re-verify its
    amount and currency)."""
    _, gateway_id, _, amount, currency = FIXTURES[name]
    row = {**PENDING_ROW, "transaction_id": gateway_id, "amount": amount, "quantity": 1, "currency": currency}
    if name == "telr":
        # Telr checks the order ref initiate_payment stored.
        row["ipn_dump"] = {"telr_order_ref": "r"}
    if name == "paddle":
        # The row asked for the items' price (checked against what was billed); completion then
        # reports and stores the tax-inclusive grand total.
        row["amount"] = PADDLE_FIXTURE_SUBTOTAL
    return row


def _signed(name, fake_crud, payment_fixture, valid=True):
    """A provider with real dispatch over fake_crud, and the fixture's webhook params."""
    fixture = payment_fixture(name, FIXTURES[name][0])
    body = fixture["body"].encode("utf-8")
    if name == "paypal":
        provider = _paypal_provider(fake_crud, "SUCCESS" if valid else "FAILURE")
        headers = dict(fixture["headers"])
        return provider, {
            "service": "main", "payload": body, "signature": headers["paypal-transmission-sig"], "headers": headers,
        }
    if name == "paystack":
        provider = _paystack_provider(fake_crud)
        # The re-verify answers with the same transaction the event reports.
        provider._paystack_http = AsyncMock(return_value=json.loads(fixture["body"])["data"])
        other = hmac.new(b"sk_test_other", body, hashlib.sha512).hexdigest()
        return provider, _paystack_params(body, fixture["headers"]["x-paystack-signature"] if valid else other)
    if name == "flutterwave":
        provider = _flutterwave_provider(fake_crud)
        # The re-verify answers with the same transaction the event reports.
        provider._flutterwave_http = AsyncMock(return_value=json.loads(fixture["body"])["data"])
        return provider, _flutterwave_params(body, fixture["headers"]["verif-hash"] if valid else "other-hash")
    if name == "telr":
        provider = _telr_provider(fake_crud, TELR_SECRET if valid else "other")
        # The check answers with the advice's order, paid.
        provider._telr_http = AsyncMock(return_value={"order": {
            "ref": "r", "cartid": "kirak-ref", "amount": "1.500", "currency": "KWD",
            "status": {"code": 3, "text": "Paid"}, "transaction": {"ref": "040029158825", "status": "A"},
        }})
        return provider, {"service": "main", "payload": body, "headers": fixture["headers"]}
    if name == "omise":
        provider = _omise_provider(fake_crud)
        # The re-read charge is the event's own.
        provider._omise_http = AsyncMock(return_value=json.loads(fixture["body"])["data"])
        return provider, _omise_params(body, OMISE_RAW_SECRET if valid else b"other")
    if name == "airwallex":
        provider = _airwallex_provider(fake_crud)

        async def http(method, path, **kw):
            # The re-read link (as in the event) and its successful payment intent.
            if "/payment_links/" in path:
                return json.loads(fixture["body"])["data"]["object"]
            return {"id": "int_1", "status": "SUCCEEDED", "amount": 165.15, "currency": "EUR"}

        provider._airwallex_http = http
        return provider, _airwallex_params(body, AIRWALLEX_SECRET if valid else "other")
    if name == "xendit":
        provider = _xendit_provider(fake_crud)
        # The re-read answers with the callback's own invoice.
        provider._xendit_http = AsyncMock(return_value=json.loads(fixture["body"]))
        return provider, _xendit_params(body, XENDIT_TOKEN if valid else "other-token")
    if name == "mercadopago":
        provider = _mercadopago_provider(fake_crud)
        # The re-read answers with the fixture's payment, approved for the pending row.
        provider._mercadopago_http = AsyncMock(return_value={
            "id": int(MERCADOPAGO_DATA_ID), "status": "approved", "external_reference": "kirak-ref",
            "currency_id": "BRL", "transaction_amount": 100.0, "metadata": {},
        })
        return provider, _mercadopago_params(body, fixture["headers"], MERCADOPAGO_SECRET if valid else "other")
    signature = fixture["headers"]["paddle-signature"] if valid else _paddle_signature(body, secret="other")
    return _paddle_provider(fake_crud), _paddle_params(body, signature)


@pytest.mark.parametrize("name", FIXTURES)
class TestSignedFixtureResult:
    """The same contract end to end: real verification and dispatch, only the seam mocked."""

    async def test_a_completion_names_the_event_and_carries_no_success_flag(self, name, fake_crud, payment_fixture):
        _, _, event_type, amount, currency = FIXTURES[name]
        row = (await fake_crud.create("transactions", _pending_row(name)))["data"]
        provider, params = _signed(name, fake_crud, payment_fixture)

        response = await provider.handle_webhook(params)

        assert response["status"] == "success"
        data = response["data"]
        assert "success" not in data
        assert "already_processed" not in data
        assert data["event_type"] == event_type
        assert (data["transaction_id"], data["payment_status"], data["amount"], data["currency"]) == (
            row["id"], "completed", amount, currency,
        )
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"
        assert len(fake_crud.rows("webhook_events")) == 1

    async def test_a_foreign_event_is_acknowledged_without_a_write(self, name, fake_crud, payment_fixture):
        provider, params = _signed(name, fake_crud, payment_fixture)

        response = await provider.handle_webhook(params)

        assert response["status"] == "success"
        data = response["data"]
        assert "success" not in data
        assert data["already_processed"] is True
        assert data["event_type"] == FIXTURES[name][2]
        assert fake_crud.rows("transactions") == []

    async def test_an_invalid_signature_raises_before_any_write(self, name, fake_crud, payment_fixture):
        await fake_crud.create("transactions", _pending_row(name))
        provider, params = _signed(name, fake_crud, payment_fixture, valid=False)

        with pytest.raises(KirakException) as exc_info:
            await provider.handle_webhook(params)

        assert exc_info.value.code == "INVALID_WEBHOOK_SIGNATURE"
        assert exc_info.value.status_code == 400
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"
        assert fake_crud.rows("webhook_events") == []

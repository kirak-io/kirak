# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""StripeApi: the form encoding, the headers, the idempotency rule and the webhook check.

These are the parts a client of ours has to get right that the SDK used to do, so each is tested
against the wire bytes rather than against a mock of our own code.
"""
import hashlib
import hmac
import json
import time
from unittest.mock import patch
from urllib.parse import parse_qsl, urlencode

import httpx
import pytest

from kirak.core import http
from kirak.core.http import GatewayError, GatewayUnavailable
from kirak.payments.services import stripe_api
from kirak.payments.services.stripe_api import API_VERSION, SignatureError, StripeApi

SECRET_KEY = "sk_test_" + "0" * 24
WEBHOOK_SECRET = "whsec_" + "0" * 32
# The session StripeProvider creates for a one-time payment: the nested shape is the part the SDK
# used to encode.
CHECKOUT = {
    "line_items": [{
        "price_data": {"currency": "usd", "unit_amount": 2999,
                       "product_data": {"name": "Probe order"}},
        "quantity": 1,
    }],
    "mode": "payment",
    "metadata": {"user_id": "1", "db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007"},
}


def api_and_requests(handler):
    """A StripeApi whose requests the handler answers, and the list they land in."""
    seen = []

    def record(request):
        seen.append(request)
        return handler(request)

    build = http.client
    with patch.object(http, "client", lambda **kw: build(**{**kw, "transport": httpx.MockTransport(record)})):
        api = StripeApi(SECRET_KEY, timeout=5.0)
    return api, seen


def ok(body=None):
    return lambda request: httpx.Response(200, json=body if body is not None else {"id": "obj_1"})


def signed(payload: bytes, secret: str = WEBHOOK_SECRET, timestamp=None, scheme: str = "v1") -> str:
    timestamp = int(time.time()) if timestamp is None else timestamp
    digest = hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode("utf-8") + payload,
                      hashlib.sha256).hexdigest()
    return f"t={timestamp},{scheme}={digest}"


class TestFormEncoding:
    def test_nested_dicts_and_lists_become_bracket_keys(self):
        encoded = dict(stripe_api.form_pairs(CHECKOUT))
        assert encoded["line_items[0][price_data][product_data][name]"] == "Probe order"
        assert encoded["line_items[0][price_data][unit_amount]"] == "2999"
        assert encoded["line_items[0][quantity]"] == "1"
        assert encoded["metadata[db_transaction_id]"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007"
        assert encoded["mode"] == "payment"

    def test_booleans_are_stripes_spelling_not_pythons(self):
        assert dict(stripe_api.form_pairs({"paid": True, "live": False})) == {"paid": "true", "live": "false"}

    def test_none_is_left_out_as_the_sdk_leaves_it_out(self):
        assert stripe_api.form_pairs({"amount": None}) == []
        assert stripe_api.form_pairs({"a": {"b": None}}) == []
        assert stripe_api.form_pairs({"items": [None]}) == []

    def test_a_repeated_key_survives_encoding(self):
        # expand[] may appear more than once; a dict would keep only the last.
        pairs = stripe_api.form_pairs({"expand": ["customer", "invoice"]})
        assert pairs == [("expand[0]", "customer"), ("expand[1]", "invoice")]
        assert urlencode(pairs).count("expand") == 2

    def test_zero_is_sent_rather_than_dropped(self):
        # 0 is falsy but meaningful: a zero amount or a zero fee must reach Stripe.
        assert stripe_api.form_pairs({"application_fee_amount": 0}) == [("application_fee_amount", "0")]


class TestRequests:
    async def test_get_sends_the_key_and_the_pinned_version(self):
        api, seen = api_and_requests(ok({"id": "pi_1", "status": "succeeded"}))
        body = await api.get("payment_intents/pi_1")
        assert body == {"id": "pi_1", "status": "succeeded"}
        request = seen[0]
        assert request.method == "GET"
        assert str(request.url) == "https://api.stripe.com/v1/payment_intents/pi_1"
        assert request.headers["authorization"] == f"Bearer {SECRET_KEY}"
        assert request.headers["stripe-version"] == API_VERSION
        assert request.read() == b""

    async def test_get_params_go_in_the_query(self):
        api, seen = api_and_requests(ok({"data": []}))
        await api.get("refunds", {"charge": "ch_1", "limit": 100})
        assert dict(parse_qsl(seen[0].url.query.decode())) == {"charge": "ch_1", "limit": "100"}

    async def test_post_sends_a_form_body(self):
        api, seen = api_and_requests(ok())
        await api.post("checkout/sessions", CHECKOUT)
        request = seen[0]
        assert request.method == "POST"
        assert request.headers["content-type"] == "application/x-www-form-urlencoded"
        sent = dict(parse_qsl(request.read().decode()))
        assert sent["line_items[0][price_data][product_data][name]"] == "Probe order"
        assert sent["mode"] == "payment"

    async def test_every_post_carries_an_idempotency_key(self):
        api, seen = api_and_requests(ok())
        await api.post("refunds", {"payment_intent": "pi_1"})
        # Not optional: a retried POST without one charges twice.
        assert seen[0].headers["idempotency-key"]

    async def test_a_given_idempotency_key_is_used(self):
        api, seen = api_and_requests(ok())
        await api.post("refunds", {"payment_intent": "pi_1"}, idempotency_key="kirak-ref-1")
        assert seen[0].headers["idempotency-key"] == "kirak-ref-1"

    async def test_two_posts_do_not_share_a_generated_key(self):
        api, seen = api_and_requests(ok())
        await api.post("refunds", {"payment_intent": "pi_1"})
        await api.post("refunds", {"payment_intent": "pi_2"})
        assert seen[0].headers["idempotency-key"] != seen[1].headers["idempotency-key"]

    async def test_delete_takes_no_body(self):
        api, seen = api_and_requests(ok({"id": "sub_1", "deleted": True}))
        await api.delete("subscriptions/sub_1")
        assert seen[0].method == "DELETE"
        assert seen[0].read() == b""

    async def test_an_account_is_sent_for_connect(self):
        api, seen = api_and_requests(ok())
        await api.post("checkout/sessions", {"mode": "payment"}, account="acct_1")
        assert seen[0].headers["stripe-account"] == "acct_1"

    async def test_only_stripe_may_be_called(self):
        api, _ = api_and_requests(ok())
        with pytest.raises(Exception) as raised:
            await api.get("https://evil.example.com/v1/charges")
        assert "evil.example.com" in str(raised.value)


class TestErrors:
    async def test_a_rejection_keeps_stripes_reason_and_status(self):
        def refuse(request):
            return httpx.Response(404, json={"error": {"type": "invalid_request_error",
                                                       "message": "No such refund: re_1"}})

        api, _ = api_and_requests(refuse)
        with pytest.raises(GatewayError) as raised:
            await api.get("refunds/re_1")
        assert raised.value.code == "STRIPE_ERROR"
        assert raised.value.details["status"] == 404
        assert raised.value.reason == "No such refund: re_1"

    async def test_a_server_error_is_unavailable_not_a_rejection(self):
        api, _ = api_and_requests(lambda request: httpx.Response(500, json={"error": {"message": "oops"}}))
        with pytest.raises(GatewayUnavailable) as raised:
            await api.get("balance")
        # The outcome is unknown, so it must not be reported as a refusal.
        assert raised.value.code == "STRIPE_UNAVAILABLE"

    async def test_refused_credentials_are_unavailable(self):
        api, _ = api_and_requests(lambda request: httpx.Response(401, json={"error": {"message": "Invalid API Key"}}))
        with pytest.raises(GatewayError) as raised:
            await api.get("balance")
        assert raised.value.kind == "unavailable"


class TestWebhookVerification:
    def test_a_signed_payload_is_read(self):
        payload = json.dumps({"id": "evt_1", "type": "checkout.session.completed"}).encode("utf-8")
        assert stripe_api.verify_webhook(payload, signed(payload), WEBHOOK_SECRET)["id"] == "evt_1"

    def test_any_one_signature_matching_is_enough(self):
        # Stripe sends a signature per active secret while one is being rotated.
        payload = b'{"id":"evt_1"}'
        timestamp = int(time.time())
        stale = "v1=" + "0" * 64
        current = signed(payload, timestamp=timestamp).split(",")[1]
        header = f"t={timestamp},{stale},{current}"
        assert stripe_api.verify_webhook(payload, header, WEBHOOK_SECRET)["id"] == "evt_1"

    def test_a_tampered_payload_is_refused(self):
        payload = b'{"id":"evt_1"}'
        header = signed(payload)
        with pytest.raises(SignatureError):
            stripe_api.verify_webhook(payload + b" ", header, WEBHOOK_SECRET)

    def test_another_secret_is_refused(self):
        payload = b'{"id":"evt_1"}'
        with pytest.raises(SignatureError):
            stripe_api.verify_webhook(payload, signed(payload, secret="whsec_other"), WEBHOOK_SECRET)

    def test_a_replayed_timestamp_is_refused(self):
        payload = b'{"id":"evt_1"}'
        old = int(time.time()) - stripe_api.WEBHOOK_TOLERANCE_SECONDS - 60
        with pytest.raises(SignatureError):
            stripe_api.verify_webhook(payload, signed(payload, timestamp=old), WEBHOOK_SECRET)

    def test_a_header_without_a_v1_signature_is_refused(self):
        payload = b'{"id":"evt_1"}'
        with pytest.raises(SignatureError):
            stripe_api.verify_webhook(payload, signed(payload, scheme="v0"), WEBHOOK_SECRET)
        with pytest.raises(SignatureError):
            stripe_api.verify_webhook(payload, "", WEBHOOK_SECRET)

    def test_an_empty_secret_is_refused_rather_than_hashed(self):
        # An HMAC keyed with "" is one anyone can compute.
        payload = b'{"id":"evt_1"}'
        with pytest.raises(SignatureError):
            stripe_api.verify_webhook(payload, signed(payload, secret=""), "")

    def test_a_signed_payload_that_is_not_json_is_not_a_signature_error(self):
        # The sender was genuine, so there is nothing to retry with another secret.
        payload = b"not json"
        with pytest.raises(ValueError) as raised:
            stripe_api.verify_webhook(payload, signed(payload), WEBHOOK_SECRET)
        assert not isinstance(raised.value, SignatureError)

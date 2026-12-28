# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Tests for StripeProvider's public-method calling convention.

Every public method must raise KirakException on failure and return
create_success_response(data=...) on success (design Sec 4.2).

Stripe is answered at StripeApi._request, the one seam every call goes through, so a route
keyed (method, path) stands for an endpoint and a call to the wrong one is a KeyError rather
than a quiet pass. What those paths and bodies become on the wire is covered by
test_stripe_api.py and test_stripe_sdk_parity.py. Webhooks are signed for real: there is no
longer an SDK verifier to stand in for.
"""
import hashlib
import hmac
import json
import time
from unittest.mock import AsyncMock, patch

import pytest

from kirak.core.exceptions import KirakException
from kirak.payments.services.stripe import StripeProvider
from kirak.payments.services.stripe_api import StripeApi

from .conftest import fake_stripe, stripe_refusal

API_KEY = "sk_test_fake"
WEBHOOK_SECRET = "whsec_test"


def _make_provider():
    provider = StripeProvider.__new__(StripeProvider)
    provider.payments = None  # logger property falls back to logging.getLogger(...)
    provider._kirak_create = AsyncMock()
    provider._kirak_update = AsyncMock()
    provider._kirak_fetch = AsyncMock(return_value=[])
    provider.config = {}
    provider._api_key = API_KEY
    provider._api = StripeApi(API_KEY, timeout=10.0)
    provider.webhook_secret = WEBHOOK_SECRET
    provider.success_url = "https://shop.example/payment/success"
    provider.cancel_url = "https://shop.example/payment/cancel"
    return provider


def signed(payload: bytes, secret: str = WEBHOOK_SECRET) -> str:
    timestamp = int(time.time())
    digest = hmac.new(secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


def event_payload(event: dict) -> tuple:
    """(payload, signature) for an event Stripe really signed."""
    payload = json.dumps(event).encode()
    return payload, signed(payload)


class TestVerifyPayment:
    async def test_stripe_error_raises(self):
        provider = _make_provider()
        fake_stripe(provider, {("GET", "payment_intents/pi_123"): stripe_refusal(400)})
        with pytest.raises(KirakException) as ei:
            await provider.verify_payment({"payment_id": "pi_123"})
        assert ei.value.status_code == 400

    async def test_success_returns_envelope(self):
        provider = _make_provider()
        fake_stripe(provider, {("GET", "payment_intents/pi_123"): {"id": "pi_123", "status": "succeeded"}})
        result = await provider.verify_payment({"payment_id": "pi_123"})
        assert result["status"] == "success"
        assert result["data"]["status"] == "succeeded"
        assert result["data"]["payment_intent"] == {"id": "pi_123", "status": "succeeded"}


class TestRefundPayment:
    async def test_stripe_error_raises(self):
        provider = _make_provider()
        fake_stripe(provider, {("POST", "refunds"): stripe_refusal(400)})
        with pytest.raises(KirakException) as ei:
            await provider.refund_payment({"payment_id": "pi_123"})
        assert ei.value.status_code == 400

    async def test_success_returns_envelope(self):
        provider = _make_provider()
        fake_stripe(provider, {("POST", "refunds"): {"id": "re_123", "status": "succeeded"}})
        result = await provider.refund_payment({"payment_id": "pi_123"})
        assert result["status"] == "success"
        assert result["data"] == {"refund_id": "re_123", "status": "succeeded"}

    async def test_idempotency_key_is_forwarded_to_stripe(self):
        """A network retry of the same refund request must not create a second refund
        at Stripe -- passing the caller's idempotency_key through to Stripe's own API
        is what actually prevents that (kirak's own idempotency_key feature on
        initiate_payment only short-circuits before reaching the provider at all)."""
        provider = _make_provider()
        calls = fake_stripe(provider, {("POST", "refunds"): {"id": "re_123", "status": "succeeded"}})
        await provider.refund_payment({"payment_id": "pi_123", "idempotency_key": "key-1"})
        # Derived from the caller's key and the PaymentIntent: Stripe's key space is the
        # whole account, so the caller's key is never sent as it is.
        expected = provider._gateway_idempotency_key("refund", "pi_123", {"idempotency_key": "key-1"})
        assert expected.startswith("kirak-") and expected != "key-1"
        assert calls[0].params == {"payment_intent": "pi_123"}
        assert calls[0].idempotency_key == expected

    async def test_without_a_caller_key_stripe_still_gets_one(self):
        """Every POST carries a key, generated when the caller gave none: without one a
        transport-level retry would refund twice."""
        provider = _make_provider()
        calls = fake_stripe(provider, {("POST", "refunds"): {"id": "re_123", "status": "succeeded"}})
        await provider.refund_payment({"payment_id": "pi_123"})
        # None here means "no caller key"; StripeApi puts a uuid4 on the request itself
        # (test_stripe_api.py::test_every_post_carries_an_idempotency_key).
        assert calls[0].idempotency_key is None
        assert calls[0].params == {"payment_intent": "pi_123"}


class TestGetBillingPortal:
    async def test_missing_return_url_raises(self):
        # Stripe refuses a portal session without an absolute return_url.
        provider = _make_provider()
        provider._kirak_fetch = AsyncMock(return_value=[{"subscription_id": "sub_123"}])
        calls = fake_stripe(provider, {})
        with pytest.raises(KirakException) as ei:
            await provider.get_billing_portal({"user_id": "u1"})
        assert ei.value.code == "MISSING_RETURN_URL"
        assert ei.value.status_code == 400
        assert calls == []

    async def test_no_active_subscription_raises(self):
        provider = _make_provider()
        provider._kirak_fetch = AsyncMock(return_value=[])
        with pytest.raises(KirakException) as ei:
            await provider.get_billing_portal({"user_id": "u1", "return_url": "https://app.example.com"})
        assert ei.value.status_code == 404

    async def test_stripe_error_raises(self):
        provider = _make_provider()
        provider._kirak_fetch = AsyncMock(return_value=[{"subscription_id": "sub_123"}])
        fake_stripe(provider, {("GET", "subscriptions/sub_123"): stripe_refusal(400)})
        with pytest.raises(KirakException) as ei:
            await provider.get_billing_portal({"user_id": "u1", "return_url": "https://app.example.com"})
        assert ei.value.status_code == 400

    async def test_success_returns_envelope(self):
        provider = _make_provider()
        provider._kirak_fetch = AsyncMock(return_value=[{"subscription_id": "sub_123"}])
        calls = fake_stripe(provider, {
            ("GET", "subscriptions/sub_123"): {"id": "sub_123", "customer": "cus_123"},
            ("POST", "billing_portal/sessions"): {"url": "https://billing.stripe.com/session/abc"},
        })
        result = await provider.get_billing_portal({"user_id": "u1", "return_url": "/back"})
        assert result["status"] == "success"
        assert result["data"] == {"portal_url": "https://billing.stripe.com/session/abc"}
        assert calls[1].params == {"customer": "cus_123", "return_url": "/back"}


class TestCancelSubscription:
    async def test_cancels_immediately_by_default(self):
        provider = _make_provider()
        calls = fake_stripe(provider, {("DELETE", "subscriptions/sub_1"): {"id": "sub_1", "status": "canceled"}})
        result = await provider.cancel_subscription({"subscription_id": "sub_1"})
        assert (calls[0].method, calls[0].path) == ("DELETE", "subscriptions/sub_1")
        assert result["status"] == "success"
        assert result["data"] == {"subscription_id": "sub_1", "status": "canceled"}

    async def test_cancels_at_period_end_when_requested(self):
        provider = _make_provider()
        calls = fake_stripe(provider, {("POST", "subscriptions/sub_1"): {"id": "sub_1", "status": "active"}})
        result = await provider.cancel_subscription({"subscription_id": "sub_1", "at_period_end": True})
        assert calls[0].params == {"cancel_at_period_end": True}
        assert result["status"] == "success"

    async def test_stripe_error_raises(self):
        provider = _make_provider()
        fake_stripe(provider, {("DELETE", "subscriptions/sub_1"): stripe_refusal(400)})
        with pytest.raises(KirakException) as ei:
            await provider.cancel_subscription({"subscription_id": "sub_1"})
        assert ei.value.code == "STRIPE_ERROR"
        assert ei.value.status_code == 400


class TestUpdateSubscription:
    async def test_updates_the_subscription_item_price(self):
        provider = _make_provider()
        calls = fake_stripe(provider, {
            ("GET", "subscriptions/sub_1"): {"items": {"data": [{"id": "si_1"}]}},
            ("POST", "subscriptions/sub_1"): {"id": "sub_1", "status": "active"},
        })
        result = await provider.update_subscription({"subscription_id": "sub_1", "new_plan_id": "price_new"})
        assert calls[1].params == {"items": [{"id": "si_1", "price": "price_new"}]}
        assert result["status"] == "success"
        assert result["data"] == {"subscription_id": "sub_1", "status": "active"}

    async def test_passes_quantity_when_given(self):
        provider = _make_provider()
        calls = fake_stripe(provider, {
            ("GET", "subscriptions/sub_1"): {"items": {"data": [{"id": "si_1"}]}},
            ("POST", "subscriptions/sub_1"): {"id": "sub_1", "status": "active"},
        })
        await provider.update_subscription({
            "subscription_id": "sub_1", "new_plan_id": "price_new", "quantity": 3,
        })
        assert calls[1].params == {"items": [{"id": "si_1", "price": "price_new", "quantity": 3}]}

    async def test_stripe_error_raises(self):
        provider = _make_provider()
        fake_stripe(provider, {("GET", "subscriptions/sub_1"): stripe_refusal(400)})
        with pytest.raises(KirakException) as ei:
            await provider.update_subscription({"subscription_id": "sub_1", "new_plan_id": "price_new"})
        assert ei.value.code == "STRIPE_ERROR"


class TestPauseSubscription:
    async def test_pauses_with_void_behavior(self):
        provider = _make_provider()
        paused = {"id": "sub_1", "status": "active", "pause_collection": {"behavior": "void"}}
        calls = fake_stripe(provider, {("POST", "subscriptions/sub_1"): paused})
        result = await provider.pause_subscription({"subscription_id": "sub_1"})
        assert calls[0].params == {"pause_collection": {"behavior": "void"}}
        assert result["status"] == "success"
        assert result["data"] == {"subscription_id": "sub_1", "status": "paused"}

    async def test_stripe_error_raises(self):
        provider = _make_provider()
        fake_stripe(provider, {("POST", "subscriptions/sub_1"): stripe_refusal(400)})
        with pytest.raises(KirakException) as ei:
            await provider.pause_subscription({"subscription_id": "sub_1"})
        assert ei.value.code == "STRIPE_ERROR"


def _stripe_sub(status="active", pause_collection=None, cancel_at_period_end=False, cancel_at=None):
    return {"id": "sub_1", "status": status, "pause_collection": pause_collection,
            "cancel_at_period_end": cancel_at_period_end, "cancel_at": cancel_at}


class TestResumeSubscription:
    """Resume undoes a pause and / or a scheduled cancel, in one update."""

    async def _resume(self, provider, current):
        calls = fake_stripe(provider, {
            ("GET", "subscriptions/sub_1"): current,
            ("POST", "subscriptions/sub_1"): {**current, "status": "active"},
        })
        result = await provider.resume_subscription({"subscription_id": "sub_1"})
        return result, [c for c in calls if c.method == "POST"]

    async def test_a_paused_subscription_resumes(self):
        provider = _make_provider()
        result, posts = await self._resume(provider, _stripe_sub(pause_collection={"behavior": "void"}))
        assert [p.params for p in posts] == [{"pause_collection": ""}]
        assert result["data"] == {"subscription_id": "sub_1", "status": "active", "undid": ["pause"]}
        provider._kirak_update.assert_not_awaited()

    async def test_a_scheduled_cancel_is_removed_and_recorded(self):
        provider = _make_provider()
        result, posts = await self._resume(provider, _stripe_sub(cancel_at_period_end=True))
        assert [p.params for p in posts] == [{"cancel_at_period_end": False}]
        assert result["data"]["undid"] == ["scheduled_cancel"]
        provider._kirak_update.assert_awaited_once_with(
            "subscriptions", where={"subscription_id": "sub_1", "payment_service": "stripe"},
            data={"cancel_at_period_end": False})

    async def test_a_cancel_at_date_is_removed(self):
        provider = _make_provider()
        _, posts = await self._resume(provider, _stripe_sub(cancel_at=1767225600))
        assert [p.params for p in posts] == [{"cancel_at_period_end": False, "cancel_at": ""}]

    async def test_both_in_one_update(self):
        provider = _make_provider()
        result, posts = await self._resume(
            provider, _stripe_sub(pause_collection={"behavior": "void"}, cancel_at_period_end=True))
        assert [p.params for p in posts] == [{"pause_collection": "", "cancel_at_period_end": False}]
        assert result["data"]["undid"] == ["pause", "scheduled_cancel"]

    async def test_nothing_to_undo_changes_nothing(self):
        provider = _make_provider()
        result, posts = await self._resume(provider, _stripe_sub())
        assert posts == []
        assert result["data"]["undid"] == []

    async def test_an_ended_subscription_is_refused(self):
        provider = _make_provider()
        fake_stripe(provider, {("GET", "subscriptions/sub_1"): _stripe_sub(status="canceled")})
        with pytest.raises(KirakException) as ei:
            await provider.resume_subscription({"subscription_id": "sub_1"})
        assert (ei.value.code, ei.value.status_code) == ("SUBSCRIPTION_ENDED", 409)

    async def test_stripe_error_raises(self):
        provider = _make_provider()
        fake_stripe(provider, {("GET", "subscriptions/sub_1"): stripe_refusal(400)})
        with pytest.raises(KirakException) as ei:
            await provider.resume_subscription({"subscription_id": "sub_1"})
        assert ei.value.code == "STRIPE_ERROR"

    async def test_a_cancel_at_period_end_is_recorded_at_once(self):
        provider = _make_provider()
        fake_stripe(provider, {("POST", "subscriptions/sub_1"): {"id": "sub_1", "status": "active"}})
        await provider.cancel_subscription({"subscription_id": "sub_1", "at_period_end": True})
        provider._kirak_update.assert_awaited_once_with(
            "subscriptions", where={"subscription_id": "sub_1", "payment_service": "stripe"},
            data={"cancel_at_period_end": True})

    async def test_the_updated_event_carries_the_flag(self):
        provider = _make_provider()
        provider._kirak_fetch = AsyncMock(return_value=[{"subscription_id": "sub_1"}])
        event = {"id": "sub_1", "status": "active", "cancel_at_period_end": True,
                 "items": {"data": [{"plan": {"id": "price_1", "interval_count": 1}}]}}
        await provider._on_subscription_updated(event)
        assert provider._kirak_update.await_args.kwargs["data"]["cancel_at_period_end"] is True
        await provider._on_subscription_updated({**event, "cancel_at_period_end": False})
        assert provider._kirak_update.await_args.kwargs["data"]["cancel_at_period_end"] is False


class TestGetDispute:
    async def test_retrieves_dispute_by_id(self):
        provider = _make_provider()
        calls = fake_stripe(provider, {
            ("GET", "disputes/dp_1"): {"id": "dp_1", "status": "warning_needs_response", "amount": 2999},
        })
        result = await provider.get_dispute({"dispute_id": "dp_1"})
        assert (calls[0].method, calls[0].path) == ("GET", "disputes/dp_1")
        assert result["status"] == "success"
        assert result["data"]["status"] == "warning_needs_response"
        assert result["data"]["dispute_id"] == "dp_1"

    async def test_stripe_error_raises(self):
        provider = _make_provider()
        fake_stripe(provider, {("GET", "disputes/dp_1"): stripe_refusal(400)})
        with pytest.raises(KirakException) as ei:
            await provider.get_dispute({"dispute_id": "dp_1"})
        assert ei.value.code == "STRIPE_ERROR"


class TestSubmitDisputeEvidence:
    async def test_submits_and_marks_submitted(self):
        provider = _make_provider()
        calls = fake_stripe(provider, {("POST", "disputes/dp_1"): {"id": "dp_1", "status": "under_review"}})
        result = await provider.submit_dispute_evidence({
            "dispute_id": "dp_1", "evidence": {"customer_communication": "..."},
        })
        assert calls[0].params == {"evidence": {"customer_communication": "..."}, "submit": True}
        assert result["status"] == "success"
        assert result["data"] == {"dispute_id": "dp_1", "status": "under_review"}

    async def test_stripe_error_raises(self):
        provider = _make_provider()
        fake_stripe(provider, {("POST", "disputes/dp_1"): stripe_refusal(400)})
        with pytest.raises(KirakException) as ei:
            await provider.submit_dispute_evidence({"dispute_id": "dp_1", "evidence": {}})
        assert ei.value.code == "STRIPE_ERROR"


CHECKOUT_PARAMS = {"amount": 1000, "currency": "usd", "type": "one_time", "name": "Widget"}
CHECKOUT_SESSION = {"id": "cs_123", "url": "https://checkout.stripe.com/pay/cs_123"}


class TestCreateCheckoutSession:
    async def test_missing_subscription_plan_id_raises(self):
        provider = _make_provider()
        provider._save_transaction = AsyncMock(return_value={"success": True, "transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"})
        with pytest.raises(KirakException) as ei:
            await provider._create_checkout_session("u1", {**CHECKOUT_PARAMS, "type": "subscription",
                                                           "name": "Pro Plan"})
        assert ei.value.status_code == 400

    async def test_transaction_save_failure_raises(self):
        provider = _make_provider()
        provider._save_transaction = AsyncMock(return_value={"success": False, "error": "db down"})
        with pytest.raises(KirakException) as ei:
            await provider._create_checkout_session("u1", CHECKOUT_PARAMS)
        assert ei.value.status_code == 500

    async def test_stripe_error_raises(self):
        provider = _make_provider()
        provider._save_transaction = AsyncMock(return_value={"success": True, "transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"})
        fake_stripe(provider, {("POST", "checkout/sessions"): stripe_refusal(400)})
        with pytest.raises(KirakException) as ei:
            await provider._create_checkout_session("u1", CHECKOUT_PARAMS)
        # Stripe refusing the request (an invalid parameter) is the caller's input: 400.
        assert ei.value.status_code == 400

    async def test_a_refused_checkout_does_not_leave_the_row_pending(self):
        """A GatewayError is a KirakException, so the arm that re-raises those untouched must
        not catch it first: the buyer never got a URL, so the row has to be failed."""
        provider = _make_provider()
        provider._save_transaction = AsyncMock(return_value={"success": True, "transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"})
        provider._fail_initiate = AsyncMock()
        fake_stripe(provider, {("POST", "checkout/sessions"): stripe_refusal(400)})
        with pytest.raises(KirakException):
            await provider._create_checkout_session("u1", CHECKOUT_PARAMS)
        provider._fail_initiate.assert_awaited_once()
        assert provider._fail_initiate.await_args.args[0] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"

    async def test_success_returns_envelope(self):
        provider = _make_provider()
        provider._save_transaction = AsyncMock(return_value={"success": True, "transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"})
        provider._update_transaction = AsyncMock(return_value={"success": True})
        fake_stripe(provider, {("POST", "checkout/sessions"): CHECKOUT_SESSION})
        result = await provider._create_checkout_session("u1", CHECKOUT_PARAMS)
        assert result["status"] == "success"
        assert result["message"] == "Stripe checkout session created"
        assert result["data"]["url"] == "https://checkout.stripe.com/pay/cs_123"
        assert result["data"]["session_id"] == "cs_123"
        assert result["data"]["reference"].startswith("kirak-")
        assert result["data"]["transaction_id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"
        assert "message" not in result["data"]

    async def test_idempotency_key_is_forwarded_to_stripe(self):
        """A network-level retry of the same checkout request must not create a second
        session at Stripe. kirak's own idempotency_key feature (Payments.initiate_payment)
        only short-circuits before the provider is called at all; forwarding the same key
        to Stripe's own API is what protects the outbound call itself."""
        provider = _make_provider()
        provider._save_transaction = AsyncMock(return_value={"success": True, "transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"})
        provider._update_transaction = AsyncMock(return_value={"success": True})
        calls = fake_stripe(provider, {("POST", "checkout/sessions"): CHECKOUT_SESSION})
        await provider._create_checkout_session("u1", {**CHECKOUT_PARAMS, "idempotency_key": "key-1"})
        ref = provider._save_transaction.call_args.args[0]["payment_meta"]["kirak_ref"]
        expected = provider._gateway_idempotency_key("checkout", ref, {"idempotency_key": "key-1"})
        assert calls[0].idempotency_key == expected != "key-1"

    async def test_without_a_caller_key_stripe_still_gets_one(self):
        provider = _make_provider()
        provider._save_transaction = AsyncMock(return_value={"success": True, "transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"})
        provider._update_transaction = AsyncMock(return_value={"success": True})
        calls = fake_stripe(provider, {("POST", "checkout/sessions"): CHECKOUT_SESSION})
        await provider._create_checkout_session("u1", CHECKOUT_PARAMS)
        assert calls[0].idempotency_key is None


class TestVerifyWebhook:
    async def test_invalid_signature_raises(self):
        provider = _make_provider()
        with pytest.raises(KirakException) as ei:
            await provider._verify_webhook(b'{"type":"test"}', "t=1,v1=" + "0" * 64)
        assert ei.value.status_code == 400
        assert ei.value.code == "INVALID_WEBHOOK_SIGNATURE"

    async def test_malformed_payload_raises(self):
        provider = _make_provider()
        # Signed by us, so the signature passes and only the JSON is wrong.
        with pytest.raises(KirakException) as ei:
            await provider._verify_webhook(b"not-json", signed(b"not-json"))
        assert ei.value.status_code == 400

    async def test_valid_signature_returns_event(self):
        provider = _make_provider()
        event = {"type": "checkout.session.completed", "data": {"object": {}}}
        result = await provider._verify_webhook(*event_payload(event))
        assert result["event"] == event


class TestHandleWebhook:
    async def test_invalid_signature_raises(self):
        provider = _make_provider()
        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook({"payload": b'{"type":"test"}', "signature": "t=1,v1=" + "0" * 64})
        assert ei.value.status_code == 400

    async def test_success_returns_envelope_with_event_type(self):
        provider = _make_provider()
        payload, signature = event_payload({"type": "some.unhandled.event", "data": {"object": {}}})
        result = await provider.handle_webhook({"payload": payload, "signature": signature})
        assert result["status"] == "success"
        assert result["data"]["event_type"] == "some.unhandled.event"

    async def test_dispatch_failure_raises_instead_of_success(self):
        """A reachable event-handler failure (the database failing while the session's
        row is read) must raise KirakException, so Stripe retries, not be wrapped in
        create_success_response."""
        provider = _make_provider()
        payload, signature = event_payload({
            "type": "checkout.session.completed",
            "data": {"object": {"id": "cs_1", "metadata": {"db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}}},
        })
        provider._kirak_event_already_processed = AsyncMock(return_value=False)
        provider._kirak_fetch = AsyncMock(side_effect=RuntimeError("database unavailable"))
        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook({"payload": payload, "signature": signature})
        assert ei.value.code == "WEBHOOK_EVENT_PROCESSING_FAILED"
        assert "database unavailable" in ei.value.message

    async def test_a_checkout_kirak_did_not_create_is_acknowledged(self):
        """A payment link or another integration on the account (no
        db_transaction_id): acknowledged, not a 500 Stripe retries for 3 days."""
        provider = _make_provider()
        provider._kirak_event_already_processed = AsyncMock(return_value=False)
        provider._kirak_mark_event_processed = AsyncMock()
        payload, signature = event_payload({
            "id": "evt_1", "type": "checkout.session.completed", "data": {"object": {"metadata": {}}},
        })
        result = await provider.handle_webhook({"payload": payload, "signature": signature})
        assert result["data"]["already_processed"] is True

    async def test_redelivered_event_short_circuits_before_dispatch(self):
        provider = _make_provider()
        provider._kirak_fetch = AsyncMock(return_value=[{"event_key": "stripe:evt_dup"}])
        payload, signature = event_payload({
            "id": "evt_dup", "type": "checkout.session.completed", "data": {"object": {}},
        })
        with patch.object(provider, "_dispatch_event") as mock_dispatch:
            result = await provider.handle_webhook({"payload": payload, "signature": signature})
        mock_dispatch.assert_not_called()
        assert result["status"] == "success"
        assert result["data"]["already_processed"] is True
        assert "Duplicate" in result["data"]["message"]

    async def test_first_delivery_dispatches_and_marks_processed(self):
        provider = _make_provider()
        payload, signature = event_payload({
            "id": "evt_new", "type": "some.unhandled.event", "data": {"object": {}},
        })
        result = await provider.handle_webhook({"payload": payload, "signature": signature})
        assert result["status"] == "success"
        provider._kirak_create.assert_awaited_once_with("webhook_events", {
            "event_key": "stripe:stripe:evt_new", "payment_service": "stripe:stripe",
            "event_type": "some.unhandled.event",
        })

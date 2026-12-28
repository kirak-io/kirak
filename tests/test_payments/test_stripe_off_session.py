# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Stripe charge_off_session and its PaymentIntent webhooks."""
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from kirak.core.exceptions import KirakException
from kirak.payments.operations.webhook import neutral_event
from kirak.payments.services.stripe import StripeProvider
from kirak.payments.services.stripe_api import StripeApi

from .conftest import fake_stripe, stripe_refusal

METHOD = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "gateway_method_id": "pm_1", "gateway_customer_id": "cus_1"}
PARAMS = {"user_id": 42, "amount": 1500, "currency": "USD", "name": "Usage", "idempotency_key": "k1",
          "initiated_by": {"role": "system", "user_id": None}, "method": METHOD}
CREATE = ("POST", "payment_intents")


def _provider(fake_crud):
    provider = StripeProvider.__new__(StripeProvider)
    provider.payments = SimpleNamespace(_kirak=fake_crud, logger=logging.getLogger("kirak.test"))
    provider.config = {"name": "stripe"}
    provider._api_key = "sk_test_fake"
    provider._api = StripeApi("sk_test_fake", timeout=10.0)
    provider.webhook_secret = "whsec_test"
    provider.success_url = "https://shop.example/payment/success"
    provider.cancel_url = "https://shop.example/payment/cancel"
    return provider


def _card_error(code, decline_code=None):
    """What a declined card is on the wire: HTTP 402 with the code in the body. The SDK
    turned this into CardError; classify turns it into a rejection carrying the same body."""
    return stripe_refusal(402, {"error": {"code": code, "decline_code": decline_code,
                                          "payment_intent": {"id": "pi_1"}}})


def _ref(fake_crud):
    """The random reference charge_off_session saved on the row (and sent to Stripe)."""
    return fake_crud.rows("transactions")[0]["payment_meta"]["kirak_ref"]


def _event(event_type, pi):
    return {"type": event_type, "data": {"object": pi}}


class TestCharge:
    async def test_creates_an_off_session_payment_intent(self, fake_crud):
        provider = _provider(fake_crud)
        calls = fake_stripe(provider, {CREATE: {"id": "pi_1", "status": "succeeded"}})
        result = await provider.charge_off_session(dict(PARAMS))
        sent = calls[0].params
        assert sent["off_session"] is True and sent["confirm"] is True
        assert (sent["customer"], sent["payment_method"]) == ("cus_1", "pm_1")
        assert sent["currency"] == "usd"
        ref = sent["metadata"]["kirak_ref"]
        assert calls[0].idempotency_key == provider._gateway_idempotency_key("off_session", ref, PARAMS) != "k1"
        assert sent["metadata"]["kirak_off_session"] == "1"
        assert sent["metadata"]["kirak_instance"] == "stripe"
        assert result["data"]["status"] == "completed"
        assert result["data"]["gateway_payment_id"] == "pi_1"

    async def test_the_charge_carries_the_rows_random_reference(self, fake_crud):
        provider = _provider(fake_crud)
        calls = fake_stripe(provider, {CREATE: {"id": "pi_1", "status": "succeeded"}})
        await provider.charge_off_session(dict(PARAMS))
        ref = calls[0].params["metadata"]["kirak_ref"]
        assert ref.startswith("kirak-") and len(ref) == 38
        assert fake_crud.rows("transactions")[0]["payment_meta"]["kirak_ref"] == ref

    async def test_sync_success_leaves_completion_to_webhook(self, fake_crud):
        provider = _provider(fake_crud)
        fake_stripe(provider, {CREATE: {"id": "pi_1", "status": "succeeded"}})
        await provider.charge_off_session(dict(PARAMS))
        row = fake_crud.rows("transactions")[0]
        assert row["payment_status"] == "processing"
        assert row["transaction_id"] == "pi_1"

    async def test_decline_is_failed_with_code(self, fake_crud):
        provider = _provider(fake_crud)
        fake_stripe(provider, {CREATE: _card_error("card_declined", "insufficient_funds")})
        result = await provider.charge_off_session(dict(PARAMS))
        assert result["data"]["status"] == "failed"
        assert result["data"]["decline_code"] == "insufficient_funds"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "failed"

    async def test_authentication_required_is_requires_action(self, fake_crud):
        provider = _provider(fake_crud)
        fake_stripe(provider, {CREATE: _card_error("authentication_required")})
        result = await provider.charge_off_session(dict(PARAMS))
        assert result["data"]["status"] == "requires_action"
        assert "decline_code" not in result["data"]
        assert fake_crud.rows("transactions")[0]["payment_status"] == "requires_action"

    async def test_other_stripe_errors_raise_and_mark_failed(self, fake_crud):
        """A 400 is Kirak's own bad request, not the card's: the charge did not happen."""
        provider = _provider(fake_crud)
        fake_stripe(provider, {CREATE: stripe_refusal(400)})
        with pytest.raises(KirakException) as ei:
            await provider.charge_off_session(dict(PARAMS))
        assert ei.value.code == "STRIPE_ERROR"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "failed"

    async def test_refused_credentials_raise_and_mark_failed(self, fake_crud):
        """401 is a configuration problem, and nothing was charged."""
        provider = _provider(fake_crud)
        fake_stripe(provider, {CREATE: stripe_refusal(401)})
        with pytest.raises(KirakException):
            await provider.charge_off_session(dict(PARAMS))
        assert fake_crud.rows("transactions")[0]["payment_status"] == "failed"

    async def test_connection_error_leaves_processing(self, fake_crud):
        from kirak.core.http import GatewayUnavailable

        provider = _provider(fake_crud)
        fake_stripe(provider, {CREATE: GatewayUnavailable("STRIPE", "STRIPE request failed")})
        result = await provider.charge_off_session(dict(PARAMS))
        assert result["data"]["status"] == "processing"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "processing"

    async def test_api_error_leaves_processing(self, fake_crud):
        provider = _provider(fake_crud)
        fake_stripe(provider, {CREATE: stripe_refusal(500)})
        result = await provider.charge_off_session(dict(PARAMS))
        assert result["data"]["status"] == "processing"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "processing"

    async def test_a_rate_limit_leaves_processing_rather_than_failed(self, fake_crud):
        """429 is an unknown outcome once a key is on the request: Stripe may have taken it.
        The SDK's RateLimitError used to land in the failed arm."""
        provider = _provider(fake_crud)
        fake_stripe(provider, {CREATE: stripe_refusal(429)})
        result = await provider.charge_off_session(dict(PARAMS))
        assert result["data"]["status"] == "processing"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "processing"

    def test_capability(self, fake_crud):
        assert "off_session" in _provider(fake_crud).capabilities


class TestWebhooks:
    async def test_succeeded_completes_once(self, fake_crud):
        provider = _provider(fake_crud)
        fake_stripe(provider, {CREATE: {"id": "pi_1", "status": "succeeded"}})
        charged = await provider.charge_off_session(dict(PARAMS))
        tid = charged["data"]["transaction_id"]
        pi = {"id": "pi_1", "metadata": {"kirak_off_session": "1", "db_transaction_id": str(tid), "user_id": "42", "kirak_ref": _ref(fake_crud)}}
        first = await provider._dispatch_event(_event("payment_intent.succeeded", pi))
        second = await provider._dispatch_event(_event("payment_intent.succeeded", pi))
        assert neutral_event(StripeProvider.EVENT_MAP.get(first["event_type"])) == "payment_completed"
        assert "already_processed" not in first
        assert (first["amount"], first["currency"]) == (1500, "USD")
        assert second["already_processed"] is True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_succeeded_amount_is_an_int_when_the_row_holds_a_decimal(self, fake_crud):
        """A database driver can return the amount column as a Decimal."""
        from decimal import Decimal

        provider = _provider(fake_crud)
        fake_stripe(provider, {CREATE: {"id": "pi_1", "status": "succeeded"}})
        charged = await provider.charge_off_session(dict(PARAMS))
        tid = charged["data"]["transaction_id"]
        fake_crud.rows("transactions")[0]["amount"] = Decimal("1500")
        pi = {"id": "pi_1", "metadata": {"kirak_off_session": "1", "db_transaction_id": str(tid), "user_id": "42", "kirak_ref": _ref(fake_crud)}}
        result = await provider._dispatch_event(_event("payment_intent.succeeded", pi))
        assert type(result["amount"]) is int
        assert result["amount"] == 1500

    async def test_webhook_first_then_sync_does_not_downgrade(self, fake_crud):
        provider = _provider(fake_crud)
        pi = {"id": "pi_1", "status": "succeeded"}
        original = provider._save_off_session_transaction

        async def save_then_webhook(params):
            tid = await original(params)
            event_pi = {"id": "pi_1", "metadata": {"kirak_off_session": "1", "db_transaction_id": str(tid), "kirak_ref": _ref(fake_crud)}}
            await provider._dispatch_event(_event("payment_intent.succeeded", event_pi))
            return tid

        provider._save_off_session_transaction = save_then_webhook
        fake_stripe(provider, {CREATE: pi})
        await provider.charge_off_session(dict(PARAMS))
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_a_payment_intent_of_another_database_is_not_claimed(self, fake_crud):
        """Another Kirak database on the same Stripe account names its own, equally
        numbered, row; only the random reference tells them apart."""
        provider = _provider(fake_crud)
        calls = fake_stripe(provider, {CREATE: {"id": "pi_1", "status": "processing"}})
        await provider.charge_off_session(dict(PARAMS))
        sent = calls[0].params["metadata"]
        other = {"id": "pi_other", "metadata": {**sent, "kirak_ref": "kirak-" + "0" * 32}}

        ignored = await provider._dispatch_event(_event("payment_intent.succeeded", other))
        assert ignored["already_processed"] is True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "processing"
        completed = await provider._dispatch_event(_event("payment_intent.succeeded", {"id": "pi_1", "metadata": sent}))

        assert "already_processed" not in completed
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_checkout_payment_intent_is_ignored(self, fake_crud):
        provider = _provider(fake_crud)
        result = await provider._dispatch_event(_event("payment_intent.succeeded", {"id": "pi_9", "metadata": {}}))
        assert StripeProvider.EVENT_MAP.get(result.get("event_type", "payment_intent.succeeded")) is None

    async def test_failed_with_authentication_required(self, fake_crud):
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "processing", "payment_service": "stripe"})
        pi = {"id": "pi_1", "metadata": {"kirak_off_session": "1", "db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"},
              "last_payment_error": {"code": "authentication_required"}}
        result = await provider._dispatch_event(_event("payment_intent.payment_failed", pi))
        assert neutral_event(StripeProvider.EVENT_MAP.get(result["event_type"])) == "payment_action_required"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "requires_action"

    async def test_failed_decline(self, fake_crud):
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "processing", "payment_service": "stripe"})
        pi = {"id": "pi_1", "metadata": {"kirak_off_session": "1", "db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"},
              "last_payment_error": {"code": "card_declined", "decline_code": "expired_card"}}
        result = await provider._dispatch_event(_event("payment_intent.payment_failed", pi))
        assert neutral_event(StripeProvider.EVENT_MAP.get(result["event_type"])) == "payment_failed"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "failed"

    @pytest.mark.parametrize("error_code", ["card_declined", "authentication_required"])
    async def test_redelivered_failure_is_already_processed(self, fake_crud, error_code):
        """Connect has no event-id dedup: a second identical payment_failed must not
        report payment_failed / payment_action_required again."""
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "processing", "payment_service": "stripe"})
        pi = {"id": "pi_1", "metadata": {"kirak_off_session": "1", "db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"},
              "last_payment_error": {"code": error_code}}
        first = await provider._dispatch_event(_event("payment_intent.payment_failed", pi))
        second = await provider._dispatch_event(_event("payment_intent.payment_failed", pi))
        assert "already_processed" not in first
        assert second["already_processed"] is True

    async def test_webhook_after_a_sync_decline_still_reports_the_failure(self, fake_crud):
        """The charge call already wrote FAILED; the webhook's first delivery must still
        report payment_failed (only a repeat of the webhook is already_processed)."""
        provider = _provider(fake_crud)
        fake_stripe(provider, {CREATE: _card_error("card_declined", "insufficient_funds")})
        charged = await provider.charge_off_session(dict(PARAMS))
        pi = {"id": "pi_1", "metadata": {"kirak_off_session": "1", "db_transaction_id": str(charged["data"]["transaction_id"]),
                                          "kirak_ref": _ref(fake_crud)},
              "last_payment_error": {"code": "card_declined"}}
        result = await provider._dispatch_event(_event("payment_intent.payment_failed", pi))
        assert "already_processed" not in result
        assert neutral_event(StripeProvider.EVENT_MAP.get(result["event_type"])) == "payment_failed"

    async def test_payment_intent_tagged_for_another_instance_is_not_claimed(self, fake_crud):
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "processing", "payment_service": "stripe"})
        pi = {"id": "pi_1", "metadata": {"kirak_off_session": "1", "db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "kirak_instance": "connect"},
              "last_payment_error": {"code": "card_declined"}}
        succeeded = await provider._dispatch_event(_event("payment_intent.succeeded", pi))
        failed = await provider._dispatch_event(_event("payment_intent.payment_failed", pi))
        assert succeeded == {"success": True, "message": "Handled by another instance", "already_processed": True}
        assert failed == {"success": True, "message": "Handled by another instance", "already_processed": True}
        assert fake_crud.rows("transactions")[0]["payment_status"] == "processing"

    async def test_untagged_payment_intent_for_another_instances_row_is_not_claimed(self, fake_crud):
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "processing", "payment_service": "connect"})
        pi = {"id": "pi_1", "metadata": {"kirak_off_session": "1", "db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"},
              "last_payment_error": {"code": "card_declined"}}
        succeeded = await provider._dispatch_event(_event("payment_intent.succeeded", pi))
        failed = await provider._dispatch_event(_event("payment_intent.payment_failed", pi))
        assert succeeded["success"] is True and "event_type" not in succeeded
        assert failed["success"] is True and "event_type" not in failed
        assert fake_crud.rows("transactions")[0]["payment_status"] == "processing"


class TestCheckoutSessionIsStored:
    async def test_no_url_is_returned_when_the_session_id_is_not_stored(self, fake_crud):
        """The webhook completes only the row holding the session's id, so a checkout
        whose id could not be stored must never be paid."""
        provider = _provider(fake_crud)
        provider._kirak_update = AsyncMock(side_effect=RuntimeError("database is down"))
        params = {"user_id": 42, "amount": 1000, "currency": "USD", "name": "Pro", "type": "one_time"}
        fake_stripe(provider, {("POST", "checkout/sessions"): {"id": "cs_1", "url": "u"}})
        with pytest.raises(KirakException):
            await provider.initiate_payment(params)


class TestPaymentMetaIsKept:
    async def test_checkout_row_keeps_payment_meta(self, fake_crud):
        provider = _provider(fake_crud)
        params = {"user_id": 42, "amount": 1000, "currency": "USD", "name": "Pro", "type": "one_time",
                  "payment_meta": {"recovers_transaction_id": 5}}
        fake_stripe(provider, {("POST", "checkout/sessions"): {"id": "cs_1", "url": "u"}})
        await provider.initiate_payment(params)
        meta = fake_crud.rows("transactions")[0]["payment_meta"]
        assert meta["recovers_transaction_id"] == 5 and meta["kirak_ref"].startswith("kirak-")

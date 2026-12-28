# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Tests for RazorpayProvider's public-method calling convention.

Every public method must raise KirakException on failure and return
create_success_response(data=...) on success (design Sec 4.2).
"""
import pytest

pytest.importorskip("razorpay")

from unittest.mock import AsyncMock, MagicMock, patch

import razorpay as razorpay_sdk

from kirak.core.exceptions import KirakException
from kirak.payments.services.razorpay import RazorpayProvider


def _make_provider():
    provider = RazorpayProvider.__new__(RazorpayProvider)
    provider.payments = None  # logger property falls back to logging.getLogger(...)
    provider._kirak_create = AsyncMock()
    provider._kirak_update = AsyncMock()
    provider._kirak_fetch = AsyncMock(return_value=[])
    provider.config = {}
    provider.client = MagicMock()
    provider.client.plan.fetch.return_value = {"item": {"amount": 10000, "currency": "INR"}}
    provider.key_id = "rzp_test_fakeid"
    provider.key_secret = "fake_secret"
    provider.webhook_secret = "whsec_test"
    provider.success_url = "/payment/success"
    provider.cancel_url = "/payment/cancel"
    return provider


def _bad_request_error(msg="bad request"):
    return razorpay_sdk.errors.BadRequestError(msg)


class TestVerifyPayment:
    async def test_razorpay_error_raises(self):
        provider = _make_provider()
        with patch.object(provider.client.payment, "fetch", side_effect=_bad_request_error()):
            with pytest.raises(KirakException) as ei:
                await provider.verify_payment({"payment_id": "pay_123"})
            assert ei.value.status_code == 400

    async def test_success_returns_envelope(self):
        provider = _make_provider()
        with patch.object(
            provider.client.payment, "fetch",
            return_value={"id": "pay_123", "status": "captured"},
        ):
            result = await provider.verify_payment({"payment_id": "pay_123"})
        assert result["status"] == "success"
        assert result["data"]["status"] == "captured"


class TestRefundPayment:
    async def test_razorpay_error_raises(self):
        provider = _make_provider()
        with patch.object(provider.client.payment, "refund", side_effect=_bad_request_error()):
            with pytest.raises(KirakException) as ei:
                await provider.refund_payment({"payment_id": "pay_123"})
            assert ei.value.status_code == 400

    async def test_success_returns_envelope(self):
        provider = _make_provider()
        with patch.object(
            provider.client.payment, "refund",
            return_value={"id": "rfnd_123", "status": "processed"},
        ):
            result = await provider.refund_payment({"payment_id": "pay_123"})
        assert result["status"] == "success"
        assert result["data"] == {"refund_id": "rfnd_123", "status": "processed"}

    async def test_idempotency_key_is_forwarded_to_razorpay(self):
        """A network retry of the same refund request must not create a second refund
        at Razorpay -- passing the caller's idempotency_key through as the
        X-Refund-Idempotency header is what actually prevents that (kirak's own
        idempotency_key feature on initiate_payment only short-circuits before
        reaching the provider at all, and refund_payment is a separate call)."""
        provider = _make_provider()
        with patch.object(
            provider.client.payment, "refund",
            return_value={"id": "rfnd_123", "status": "processed"},
        ) as mock_refund:
            await provider.refund_payment({"payment_id": "pay_123", "idempotency_key": "key-1"})
            await provider.refund_payment({"payment_id": "pay_123", "idempotency_key": "key-1"})
            await provider.refund_payment({"payment_id": "pay_456", "idempotency_key": "key-1"})
        keys = [call.kwargs["headers"]["X-Refund-Idempotency"] for call in mock_refund.call_args_list]
        # Derived, never the caller's key as it is: the account shares one key space.
        assert keys[0] == keys[1] != keys[2]
        assert keys[0].startswith("kirak-") and "key-1" not in keys[0]

    async def test_omitted_idempotency_key_is_not_sent(self):
        provider = _make_provider()
        with patch.object(
            provider.client.payment, "refund",
            return_value={"id": "rfnd_123", "status": "processed"},
        ) as mock_refund:
            await provider.refund_payment({"payment_id": "pay_123"})
        mock_refund.assert_called_once_with("pay_123", {})


class TestCreatePaymentLink:
    async def test_transaction_save_failure_raises(self):
        provider = _make_provider()
        provider._save_transaction = AsyncMock(return_value={"success": False, "error": "db down"})
        with pytest.raises(KirakException) as ei:
            await provider._create_payment_link("u1", {
                "amount": 1000, "currency": "INR", "type": "one_time", "name": "Widget",
            })
        assert ei.value.status_code == 500

    async def test_razorpay_error_raises(self):
        provider = _make_provider()
        provider._save_transaction = AsyncMock(return_value={"success": True, "transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"})
        with patch.object(provider.client.payment_link, "create", side_effect=_bad_request_error()):
            with pytest.raises(KirakException) as ei:
                await provider._create_payment_link("u1", {
                    "amount": 1000, "currency": "INR", "type": "one_time", "name": "Widget",
                })
            assert ei.value.status_code == 400

    async def test_success_returns_envelope(self):
        provider = _make_provider()
        provider._save_transaction = AsyncMock(return_value={"success": True, "transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"})
        provider._update_transaction = AsyncMock(return_value={"success": True})
        with patch.object(
            provider.client.payment_link, "create",
            return_value={"id": "plink_123", "short_url": "https://rzp.io/l/abc"},
        ):
            result = await provider._create_payment_link("u1", {
                "amount": 1000, "currency": "INR", "type": "one_time", "name": "Widget",
            })
        assert result["status"] == "success"
        assert result["data"]["url"] == "https://rzp.io/l/abc"
        assert result["data"]["payment_link_id"] == "plink_123"
        assert result["data"]["reference"].startswith("kirak-")
        assert result["data"]["transaction_id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"


class TestCreateSubscription:
    async def test_missing_subscription_plan_id_raises(self):
        provider = _make_provider()
        with pytest.raises(KirakException) as ei:
            await provider._create_subscription("u1", {})
        assert ei.value.status_code == 400

    async def test_transaction_save_failure_raises(self):
        provider = _make_provider()
        provider._save_transaction = AsyncMock(return_value={"success": False, "error": "db down"})
        with pytest.raises(KirakException) as ei:
            await provider._create_subscription("u1", {"subscription_plan_id": "plan_1"})
        assert ei.value.status_code == 500

    async def test_razorpay_error_raises(self):
        provider = _make_provider()
        with patch.object(provider.client.plan, "fetch", side_effect=_bad_request_error()):
            with pytest.raises(KirakException) as ei:
                await provider._create_subscription("u1", {"subscription_plan_id": "plan_1"})
            assert ei.value.status_code == 400

    async def test_success_returns_envelope(self):
        provider = _make_provider()
        provider._save_transaction = AsyncMock(return_value={"success": True, "transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"})
        provider._update_transaction = AsyncMock(return_value={"success": True})
        with \
             patch.object(
                 provider.client.subscription, "create",
                 return_value={"id": "sub_123", "short_url": "https://rzp.io/s/abc"},
             ):
            result = await provider._create_subscription("u1", {"subscription_plan_id": "plan_1"})
        assert result["status"] == "success"
        assert result["data"]["subscription_id"] == "sub_123"
        assert result["data"]["reference"].startswith("kirak-")
        assert result["data"]["url"] == "https://rzp.io/s/abc"

    async def test_omitted_quantity_defaults_to_one(self):
        provider = _make_provider()
        provider._save_transaction = AsyncMock(return_value={"success": True, "transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"})
        provider._update_transaction = AsyncMock(return_value={"success": True})
        with \
             patch.object(
                 provider.client.subscription, "create",
                 return_value={"id": "sub_123", "short_url": "https://rzp.io/s/abc"},
             ) as mock_create:
            await provider._create_subscription("u1", {"subscription_plan_id": "plan_1"})
        assert mock_create.call_args[0][0]["quantity"] == 1
        assert provider._save_transaction.call_args[0][0]["quantity"] == 1

    async def test_caller_supplied_quantity_reaches_razorpay(self):
        """Regression: quantity multiplies the plan's amount at Razorpay (5 seats at
        $100/plan = $500/invoice). Hardcoding 1 here silently undercharges any caller
        that requests more than one seat."""
        provider = _make_provider()
        provider._save_transaction = AsyncMock(return_value={"success": True, "transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"})
        provider._update_transaction = AsyncMock(return_value={"success": True})
        with patch.object(
            provider.client.subscription, "create",
            return_value={"id": "sub_123", "short_url": "https://rzp.io/s/abc"},
        ) as mock_create:
            await provider._create_subscription("u1", {"subscription_plan_id": "plan_1", "quantity": 5})
        assert mock_create.call_args[0][0]["quantity"] == 5
        assert provider._save_transaction.call_args[0][0]["quantity"] == 5

    async def test_the_row_records_the_plan_price_not_the_callers(self):
        """Razorpay charges the plan, so the row must say what the plan costs,
        whatever amount / currency the caller sent."""
        provider = _make_provider()
        provider._save_transaction = AsyncMock(return_value={"success": True, "transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"})
        provider._update_transaction = AsyncMock(return_value={"success": True})
        provider.client.subscription.create.return_value = {"id": "sub_123", "short_url": "u"}
        await provider._create_subscription(
            "u1", {"subscription_plan_id": "plan_1", "amount": 50, "currency": "USD"},
        )
        saved = provider._save_transaction.call_args[0][0]
        assert (saved["amount"], saved["currency"]) == (10000, "INR")

    async def test_no_customer_id_is_sent(self):
        """A subscription created with customer_id has no hosted page."""
        provider = _make_provider()
        provider._save_transaction = AsyncMock(return_value={"success": True, "transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"})
        provider._update_transaction = AsyncMock(return_value={"success": True})
        provider.client.subscription.create.return_value = {"id": "sub_123", "short_url": "u"}
        await provider._create_subscription("u1", {"subscription_plan_id": "plan_1"})
        assert "customer_id" not in provider.client.subscription.create.call_args[0][0]
        provider.client.customer.create.assert_not_called()

    async def test_a_failed_gateway_call_marks_the_row_failed(self):
        """The PENDING row must not outlive a checkout that was never made."""
        provider = _make_provider()
        provider._save_transaction = AsyncMock(return_value={"success": True, "transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007"})
        provider.update_unless_settled = AsyncMock(return_value=True)
        provider.client.subscription.create.side_effect = _bad_request_error()
        with pytest.raises(KirakException):
            await provider._create_subscription("u1", {"subscription_plan_id": "plan_1"})
        tid, data = provider.update_unless_settled.call_args[0]
        assert (tid, data["payment_status"]) == ("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "failed")


class TestCancelSubscription:
    async def test_cancels_immediately_by_default(self):
        provider = _make_provider()
        with patch.object(
            provider.client.subscription, "cancel",
            return_value={"id": "sub_1", "status": "cancelled"},
        ) as mock_cancel:
            result = await provider.cancel_subscription({"subscription_id": "sub_1"})
        mock_cancel.assert_called_once_with("sub_1", {"cancel_at_cycle_end": False})
        assert result["status"] == "success"
        assert result["data"] == {"subscription_id": "sub_1", "status": "canceled"}

    async def test_cancels_at_cycle_end_when_requested(self):
        provider = _make_provider()
        with patch.object(
            provider.client.subscription, "cancel",
            return_value={"id": "sub_1", "status": "active"},
        ) as mock_cancel:
            await provider.cancel_subscription({"subscription_id": "sub_1", "at_period_end": True})
        mock_cancel.assert_called_once_with("sub_1", {"cancel_at_cycle_end": True})

    async def test_razorpay_error_raises(self):
        provider = _make_provider()
        with patch.object(provider.client.subscription, "cancel", side_effect=_bad_request_error()):
            with pytest.raises(KirakException) as ei:
                await provider.cancel_subscription({"subscription_id": "sub_1"})
        assert ei.value.code == "RAZORPAY_ERROR"


class TestUpdateSubscription:
    async def test_updates_the_plan(self):
        provider = _make_provider()
        with patch.object(
            provider.client.subscription, "edit",
            return_value={"id": "sub_1", "status": "active"},
        ) as mock_edit:
            result = await provider.update_subscription({"subscription_id": "sub_1", "new_plan_id": "plan_new"})
        mock_edit.assert_called_once_with("sub_1", {"plan_id": "plan_new", "schedule_change_at": "now"})
        assert result["status"] == "success"
        assert result["data"] == {"subscription_id": "sub_1", "status": "active"}

    async def test_passes_quantity_when_given(self):
        provider = _make_provider()
        with patch.object(
            provider.client.subscription, "edit",
            return_value={"id": "sub_1", "status": "active"},
        ) as mock_edit:
            await provider.update_subscription({
                "subscription_id": "sub_1", "new_plan_id": "plan_new", "quantity": 3,
            })
        mock_edit.assert_called_once_with(
            "sub_1", {"plan_id": "plan_new", "schedule_change_at": "now", "quantity": 3},
        )

    async def test_razorpay_error_raises(self):
        provider = _make_provider()
        with patch.object(provider.client.subscription, "edit", side_effect=_bad_request_error()):
            with pytest.raises(KirakException) as ei:
                await provider.update_subscription({"subscription_id": "sub_1", "new_plan_id": "plan_new"})
        assert ei.value.code == "RAZORPAY_ERROR"


class TestPauseSubscription:
    async def test_pauses_immediately(self):
        provider = _make_provider()
        with patch.object(
            provider.client.subscription, "pause",
            return_value={"id": "sub_1", "status": "paused"},
        ) as mock_pause:
            result = await provider.pause_subscription({"subscription_id": "sub_1"})
        mock_pause.assert_called_once_with("sub_1", {"pause_at": "now"})
        assert result["status"] == "success"
        assert result["data"] == {"subscription_id": "sub_1", "status": "paused"}

    async def test_razorpay_error_raises(self):
        provider = _make_provider()
        with patch.object(provider.client.subscription, "pause", side_effect=_bad_request_error()):
            with pytest.raises(KirakException) as ei:
                await provider.pause_subscription({"subscription_id": "sub_1"})
        assert ei.value.code == "RAZORPAY_ERROR"


class TestResumeSubscription:
    """Resume un-pauses; Razorpay cannot undo a cancel scheduled for the cycle end."""

    async def test_a_paused_subscription_resumes(self):
        provider = _make_provider()
        provider.client.subscription.fetch.return_value = {"id": "sub_1", "status": "paused"}
        provider.client.subscription.resume.return_value = {"id": "sub_1", "status": "active"}
        result = await provider.resume_subscription({"subscription_id": "sub_1"})
        provider.client.subscription.resume.assert_called_once_with("sub_1", {"resume_at": "now"})
        assert result["data"] == {"subscription_id": "sub_1", "status": "active", "undid": ["pause"]}

    async def test_an_active_subscription_changes_nothing(self):
        provider = _make_provider()
        provider.client.subscription.fetch.return_value = {"id": "sub_1", "status": "active"}
        result = await provider.resume_subscription({"subscription_id": "sub_1"})
        provider.client.subscription.resume.assert_not_called()
        assert result["data"]["undid"] == []

    async def test_a_scheduled_cancel_cannot_be_undone(self):
        provider = _make_provider()
        provider.client.subscription.fetch.return_value = {"id": "sub_1", "status": "active"}
        provider._kirak_fetch = AsyncMock(return_value=[{"cancel_at_period_end": True}])
        with pytest.raises(KirakException) as ei:
            await provider.resume_subscription({"subscription_id": "sub_1"})
        assert (ei.value.code, ei.value.status_code) == ("NOT_SUPPORTED", 501)
        provider.client.subscription.resume.assert_not_called()

    async def test_an_ended_subscription_is_refused(self):
        provider = _make_provider()
        provider.client.subscription.fetch.return_value = {"id": "sub_1", "status": "cancelled"}
        with pytest.raises(KirakException) as ei:
            await provider.resume_subscription({"subscription_id": "sub_1"})
        assert ei.value.code == "SUBSCRIPTION_ENDED"

    async def test_razorpay_error_raises(self):
        provider = _make_provider()
        provider.client.subscription.fetch.return_value = {"id": "sub_1", "status": "paused"}
        with patch.object(provider.client.subscription, "resume", side_effect=_bad_request_error()):
            with pytest.raises(KirakException) as ei:
                await provider.resume_subscription({"subscription_id": "sub_1"})
        assert ei.value.code == "RAZORPAY_ERROR"

    async def test_a_cycle_end_cancel_is_recorded(self):
        provider = _make_provider()
        provider.client.subscription.cancel.return_value = {"id": "sub_1", "status": "active"}
        await provider.cancel_subscription({"subscription_id": "sub_1", "at_period_end": True})
        provider._kirak_update.assert_awaited_once_with(
            "subscriptions", where={"subscription_id": "sub_1", "payment_service": "razorpay"},
            data={"cancel_at_period_end": True})

    async def test_an_immediate_cancel_records_no_flag(self):
        provider = _make_provider()
        provider.client.subscription.cancel.return_value = {"id": "sub_1", "status": "cancelled"}
        await provider.cancel_subscription({"subscription_id": "sub_1"})
        provider._kirak_update.assert_not_awaited()


class TestGetDispute:
    async def test_retrieves_dispute_by_id(self):
        provider = _make_provider()
        fake_dispute = {"id": "disp_1", "status": "under_review", "amount": 2999}
        with patch.object(provider.client.dispute, "fetch", return_value=fake_dispute) as mock_fetch:
            result = await provider.get_dispute({"dispute_id": "disp_1"})
        mock_fetch.assert_called_once_with("disp_1")
        assert result["status"] == "success"
        assert result["data"]["status"] == "under_review"
        assert result["data"]["dispute_id"] == "disp_1"

    async def test_razorpay_error_raises(self):
        provider = _make_provider()
        with patch.object(provider.client.dispute, "fetch", side_effect=_bad_request_error()):
            with pytest.raises(KirakException) as ei:
                await provider.get_dispute({"dispute_id": "disp_1"})
        assert ei.value.code == "RAZORPAY_ERROR"


class TestSubmitDisputeEvidence:
    async def test_contests_with_evidence(self):
        provider = _make_provider()
        with patch.object(
            provider.client.dispute, "contest",
            return_value={"id": "disp_1", "status": "under_review"},
        ) as mock_contest:
            result = await provider.submit_dispute_evidence({
                "dispute_id": "disp_1", "evidence": {"shipping_proof": ["doc_1"], "action": "submit"},
            })
        mock_contest.assert_called_once_with(
            "disp_1", {"evidence": {"shipping_proof": ["doc_1"], "action": "submit"}},
        )
        assert result["status"] == "success"
        assert result["data"] == {"dispute_id": "disp_1", "status": "under_review"}

    async def test_passes_amount_when_given(self):
        provider = _make_provider()
        with patch.object(
            provider.client.dispute, "contest",
            return_value={"id": "disp_1", "status": "under_review"},
        ) as mock_contest:
            await provider.submit_dispute_evidence({
                "dispute_id": "disp_1", "evidence": {"action": "submit"}, "amount": 500,
            })
        mock_contest.assert_called_once_with(
            "disp_1", {"evidence": {"action": "submit"}, "amount": 500},
        )

    async def test_razorpay_error_raises(self):
        provider = _make_provider()
        with patch.object(provider.client.dispute, "contest", side_effect=_bad_request_error()):
            with pytest.raises(KirakException) as ei:
                await provider.submit_dispute_evidence({"dispute_id": "disp_1", "evidence": {}})
        assert ei.value.code == "RAZORPAY_ERROR"


class TestVerifyWebhook:
    async def test_missing_secret_raises(self):
        provider = _make_provider()
        provider.webhook_secret = ""
        with pytest.raises(KirakException) as ei:
            await provider._verify_webhook(b"{}", "sig")
        assert ei.value.status_code == 500

    async def test_missing_signature_raises(self):
        provider = _make_provider()
        with pytest.raises(KirakException) as ei:
            await provider._verify_webhook(b"{}", "")
        assert ei.value.status_code == 400

    async def test_invalid_signature_raises(self):
        provider = _make_provider()
        with pytest.raises(KirakException) as ei:
            await provider._verify_webhook(b'{"event": "payment.captured"}', "wrong")
        assert ei.value.status_code == 400


class TestHandleWebhook:
    async def test_invalid_signature_raises(self):
        provider = _make_provider()
        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook({"payload": b'{"event": "x"}', "signature": "bad"})
        assert ei.value.status_code == 400

    async def test_success_returns_envelope_with_event_type(self):
        import hashlib
        import hmac
        import json

        provider = _make_provider()
        payload = json.dumps({"event": "unhandled.event", "payload": {}}).encode()
        sig = hmac.new(provider.webhook_secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
        result = await provider.handle_webhook({"payload": payload, "signature": sig})
        assert result["status"] == "success"
        assert result["data"]["event_type"] == "unhandled.event"

    async def test_dispatch_failure_raises_instead_of_success(self):
        """A reachable event-handler failure (a charge of Kirak's subscription that
        arrives before its activation) must raise KirakException, so Razorpay retries,
        not be wrapped in create_success_response."""
        import hashlib
        import hmac
        import json

        provider = _make_provider()
        # No subscriptions row yet, but the subscription's initiate row exists.
        provider._kirak_fetch = AsyncMock(side_effect=lambda model, params, *_limit, **_options: [] if model != "transactions" else [{"id": 1}])
        provider._kirak_event_already_processed = AsyncMock(return_value=False)
        payload = json.dumps({
            "event": "subscription.charged",
            "payload": {"payment": {"entity": {"id": "pay_1"}}, "subscription": {"entity": {"id": "sub_1"}}},
        }).encode()
        sig = hmac.new(provider.webhook_secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook({"payload": payload, "signature": sig})
        assert ei.value.code == "WEBHOOK_EVENT_PROCESSING_FAILED"
        assert "not activated yet" in ei.value.message

    async def test_a_payment_kirak_did_not_create_is_acknowledged(self):
        """A signed payment.captured for a dashboard payment link is not an error
        (Razorpay would retry it for 24 h and then disable the webhook)."""
        import hashlib
        import hmac
        import json

        provider = _make_provider()
        provider._kirak_event_already_processed = AsyncMock(return_value=False)
        provider._kirak_mark_event_processed = AsyncMock()
        payload = json.dumps({"event": "payment.captured", "payload": {"payment": {"entity": {"notes": {}}}}}).encode()
        sig = hmac.new(provider.webhook_secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
        result = await provider.handle_webhook({"payload": payload, "signature": sig})
        assert result["data"]["already_processed"] is True

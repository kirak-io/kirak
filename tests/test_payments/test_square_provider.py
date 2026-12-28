# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Tests for SquareProvider's public-method calling convention.

Every public method must raise KirakException on failure and return
create_success_response(data=...) on success (design Sec 4.2).
"""
import pytest

pytest.importorskip("square", reason="square SDK not installed")

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from square.core.api_error import ApiError

from kirak.core.exceptions import KirakException
from kirak.payments.services.square import SquareProvider


def _make_provider():
    provider = SquareProvider.__new__(SquareProvider)
    provider.payments = None  # logger property falls back to logging.getLogger(...)
    provider._kirak_create = AsyncMock()
    provider._kirak_update = AsyncMock()
    provider._kirak_fetch = AsyncMock(return_value=[])
    provider.config = {}
    provider.client = MagicMock()
    # The plan variation a subscription link is for: 15.00 USD a period.
    price = SimpleNamespace(amount=1500, currency="USD")
    phase = SimpleNamespace(pricing=SimpleNamespace(price_money=price), recurring_price_money=None)
    provider.client.catalog.object.get.return_value = SimpleNamespace(
        object=SimpleNamespace(subscription_plan_variation_data=SimpleNamespace(phases=[phase])),
    )
    provider.location_id = "fake_location"
    provider.webhook_signature_key = "test_square_signature_key"
    provider.webhook_notification_url = "https://example.com/webhook/square"
    provider.success_url = "/payment/success"
    provider.cancel_url = "/payment/cancel"
    return provider


class TestVerifyPayment:
    async def test_square_api_error_raises(self):
        provider = _make_provider()
        provider.client.payments.get = MagicMock(side_effect=ApiError(status_code=400, body="bad"))
        with pytest.raises(KirakException) as ei:
            await provider.verify_payment({"payment_id": "pay_123"})
        assert ei.value.status_code == 400

    async def test_result_errors_raises(self):
        provider = _make_provider()
        fake_result = MagicMock(errors=["nope"])
        provider.client.payments.get = MagicMock(return_value=fake_result)
        with pytest.raises(KirakException) as ei:
            await provider.verify_payment({"payment_id": "pay_123"})
        assert ei.value.status_code == 400

    async def test_success_returns_envelope(self):
        provider = _make_provider()
        fake_payment = MagicMock()
        fake_payment.status = "COMPLETED"
        fake_result = MagicMock(errors=None, payment=fake_payment)
        provider.client.payments.get = MagicMock(return_value=fake_result)
        result = await provider.verify_payment({"payment_id": "pay_123"})
        assert result["status"] == "success"
        assert result["data"]["status"] == "COMPLETED"  # the gateway's; the operation maps it


class TestRefundPayment:
    async def test_square_api_error_raises(self):
        provider = _make_provider()
        provider.client.refunds.refund_payment = MagicMock(side_effect=ApiError(status_code=400, body="bad"))
        with pytest.raises(KirakException) as ei:
            await provider.refund_payment({"payment_id": "pay_123"})
        assert ei.value.status_code == 400

    async def test_result_errors_raises(self):
        provider = _make_provider()
        fake_result = MagicMock(errors=["nope"])
        provider.client.refunds.refund_payment = MagicMock(return_value=fake_result)
        with pytest.raises(KirakException) as ei:
            await provider.refund_payment({"payment_id": "pay_123"})
        assert ei.value.status_code == 400

    async def test_success_returns_envelope(self):
        provider = _make_provider()
        fake_refund = MagicMock(id="rfnd_123", status="COMPLETED")
        fake_result = MagicMock(errors=None, refund=fake_refund)
        provider.client.refunds.refund_payment = MagicMock(return_value=fake_result)
        result = await provider.refund_payment({"payment_id": "pay_123"})
        assert result["status"] == "success"
        assert result["data"] == {"refund_id": "rfnd_123", "status": "COMPLETED"}  # the gateway's; the operation maps it

    async def test_caller_idempotency_key_is_forwarded(self):
        """A retry of the same refund request must reuse the caller's idempotency_key,
        not a fresh random one -- a fresh key per call defeats Square's dedup, since
        Square only recognizes a retry as a duplicate when the key matches."""
        provider = _make_provider()
        fake_refund = MagicMock(id="rfnd_123", status="COMPLETED")
        fake_result = MagicMock(errors=None, refund=fake_refund)
        provider.client.refunds.refund_payment = MagicMock(return_value=fake_result)
        await provider.refund_payment({"payment_id": "pay_123", "idempotency_key": "key-1"})
        await provider.refund_payment({"payment_id": "pay_123", "idempotency_key": "key-1"})
        keys = [c.kwargs["idempotency_key"] for c in provider.client.refunds.refund_payment.call_args_list]
        # Derived from the caller's key, never sent as it is; within Square's 45 characters.
        assert keys[0] == keys[1] and keys[0].startswith("kirak-") and len(keys[0]) <= 45
        assert keys[0] != "key-1"

    async def test_the_order_id_refunds_the_orders_payment(self):
        """The row holds the order id, which refund_payment documents as its payment_id;
        sending it to Square as a payment id answered 404 NOT_FOUND."""
        provider = _make_provider()
        provider._kirak_fetch = AsyncMock(return_value=[{"id": 7, "transaction_id": "order_1",
                                                          "ipn_dump": {"payment_id": "pay_123"}}])
        provider.client.refunds.refund_payment = MagicMock(
            return_value=MagicMock(errors=None, refund=MagicMock(id="rfnd_1", status="PENDING")))
        await provider.refund_payment({"payment_id": "order_1"})
        assert provider.client.refunds.refund_payment.call_args.kwargs["payment_id"] == "pay_123"

    async def test_an_order_without_a_stored_payment_is_read_from_square(self):
        provider = _make_provider()
        provider._kirak_fetch = AsyncMock(return_value=[{"id": 7, "transaction_id": "order_1", "ipn_dump": {}}])
        provider.client.orders.get.return_value = SimpleNamespace(
            order=SimpleNamespace(tenders=[SimpleNamespace(payment_id="pay_456")]))
        provider.client.refunds.refund_payment = MagicMock(
            return_value=MagicMock(errors=None, refund=MagicMock(id="rfnd_1", status="PENDING")))
        await provider.refund_payment({"payment_id": "order_1"})
        assert provider.client.refunds.refund_payment.call_args.kwargs["payment_id"] == "pay_456"

    async def test_omitted_idempotency_key_still_generates_one(self):
        provider = _make_provider()
        fake_refund = MagicMock(id="rfnd_123", status="COMPLETED")
        fake_result = MagicMock(errors=None, refund=fake_refund)
        provider.client.refunds.refund_payment = MagicMock(return_value=fake_result)
        await provider.refund_payment({"payment_id": "pay_123"})
        assert provider.client.refunds.refund_payment.call_args.kwargs["idempotency_key"]


class TestCreatePaymentLink:
    async def test_transaction_save_failure_raises(self):
        provider = _make_provider()
        provider._save_transaction = AsyncMock(return_value={"success": False, "error": "db down"})
        with pytest.raises(KirakException) as ei:
            await provider._create_payment_link("u1", {
                "amount": 1000, "currency": "GBP", "type": "one_time", "name": "Widget",
            })
        assert ei.value.status_code == 500

    async def test_square_api_error_raises(self):
        provider = _make_provider()
        provider._save_transaction = AsyncMock(return_value={"success": True, "transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"})
        provider.client.orders.create = MagicMock(side_effect=ApiError(status_code=500, body="bad"))
        with pytest.raises(KirakException) as ei:
            await provider._create_payment_link("u1", {
                "amount": 1000, "currency": "GBP", "type": "one_time", "name": "Widget",
            })
        assert ei.value.status_code == 500

    async def test_success_returns_envelope(self):
        provider = _make_provider()
        provider._save_transaction = AsyncMock(return_value={"success": True, "transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"})
        provider._update_transaction = AsyncMock(return_value={"success": True})
        order_result = MagicMock(errors=None, order=MagicMock(id="order_1"))
        link_result = MagicMock(
            errors=None,
            payment_link=MagicMock(url="https://square.link/abc", id="link_1", order_id="order_1"),
        )
        provider.client.orders.create = MagicMock(return_value=order_result)
        provider.client.checkout.payment_links.create = MagicMock(return_value=link_result)
        result = await provider._create_payment_link("u1", {
            "amount": 1000, "currency": "GBP", "type": "one_time", "name": "Widget",
        })
        assert result["status"] == "success"
        assert result["data"]["url"] == "https://square.link/abc"
        assert result["data"]["order_id"] == "order_1"
        assert result["data"]["reference"].startswith("kirak-")
        assert result["data"]["transaction_id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"

    async def test_the_link_carries_the_order_with_its_quantity(self):
        """A quick_pay link charges one price once; the link is created from an order whose
        line item carries the quantity, and no separate order is created."""
        provider = _make_provider()
        provider._save_transaction = AsyncMock(return_value={"success": True, "transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"})
        provider._update_transaction = AsyncMock(return_value={"success": True})
        link_result = MagicMock(
            errors=None,
            payment_link=MagicMock(url="https://square.link/abc", id="link_1", order_id="order_1"),
        )
        provider.client.orders.create = MagicMock()
        provider.client.checkout.payment_links.create = MagicMock(return_value=link_result)
        await provider._create_payment_link("u1", {
            "amount": 1000, "quantity": 3, "currency": "GBP", "type": "one_time", "name": "Widget",
            "idempotency_key": "key-1",
        })
        kwargs = provider.client.checkout.payment_links.create.call_args.kwargs
        ref = provider._save_transaction.call_args.args[0]["payment_meta"]["kirak_ref"]
        assert kwargs["idempotency_key"] == provider._gateway_idempotency_key("payment_link", ref, {"idempotency_key": "key-1"})
        assert "quick_pay" not in kwargs
        [item] = kwargs["order"]["line_items"]
        assert (item["quantity"], item["base_price_money"]["amount"]) == ("3", 1000)
        assert kwargs["order"]["reference_id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"
        provider.client.orders.create.assert_not_called()


class TestCreateSubscriptionLink:
    async def test_missing_variation_id_raises(self):
        provider = _make_provider()
        with pytest.raises(KirakException) as ei:
            await provider._create_subscription_link("u1", {})
        assert ei.value.status_code == 400

    async def test_transaction_save_failure_raises(self):
        provider = _make_provider()
        provider._save_transaction = AsyncMock(return_value={"success": False, "error": "db down"})
        with pytest.raises(KirakException) as ei:
            await provider._create_subscription_link("u1", {
                "subscription_plan_variation_id": "var_1",
            })
        assert ei.value.status_code == 500

    async def test_square_api_error_raises(self):
        provider = _make_provider()
        provider._save_transaction = AsyncMock(return_value={"success": True, "transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"})
        provider.client.checkout.payment_links.create = MagicMock(
            side_effect=ApiError(status_code=500, body="bad")
        )
        with pytest.raises(KirakException) as ei:
            await provider._create_subscription_link("u1", {
                "subscription_plan_variation_id": "var_1",
            })
        # A Square 5xx is the gateway failing, not the caller: 502.
        assert ei.value.status_code == 502

    async def test_the_plan_goes_in_checkout_options_with_its_own_price(self):
        """create() has no subscription_plan_id argument; every subscription
        checkout raised a TypeError. The call must bind to the real SDK signature."""
        import inspect

        from square.checkout.payment_links.client import PaymentLinksClient

        provider = _make_provider()
        provider._save_transaction = AsyncMock(return_value={"success": True, "transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"})
        provider._update_transaction = AsyncMock(return_value={"success": True})
        provider.client.checkout.payment_links.create = MagicMock(return_value=MagicMock(
            errors=None, payment_link=MagicMock(url="https://square.link/sub", id="link_1", order_id="order_1"),
        ))

        await provider._create_subscription_link("u1", {"subscription_plan_variation_id": "var_1", "amount": 1})

        kwargs = provider.client.checkout.payment_links.create.call_args.kwargs
        inspect.signature(PaymentLinksClient.create).bind(None, **kwargs)
        assert kwargs["checkout_options"]["subscription_plan_id"] == "var_1"
        assert kwargs["quick_pay"]["price_money"] == {"amount": 1500, "currency": "USD"}
        saved = provider._save_transaction.call_args[0][0]
        assert (saved["amount"], saved["currency"]) == (1500, "USD")

    async def test_success_returns_envelope(self):
        provider = _make_provider()
        provider._save_transaction = AsyncMock(return_value={"success": True, "transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"})
        provider._update_transaction = AsyncMock(return_value={"success": True})
        link_result = MagicMock(
            errors=None,
            payment_link=MagicMock(url="https://square.link/sub", id="link_1", order_id="order_1"),
        )
        provider.client.checkout.payment_links.create = MagicMock(return_value=link_result)
        result = await provider._create_subscription_link("u1", {
            "subscription_plan_variation_id": "var_1",
        })
        assert result["status"] == "success"
        assert result["data"]["url"] == "https://square.link/sub"
        assert result["data"]["order_id"] == "order_1"
        assert result["data"]["reference"].startswith("kirak-")

    async def test_caller_idempotency_key_is_forwarded(self):
        provider = _make_provider()
        provider._save_transaction = AsyncMock(return_value={"success": True, "transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"})
        provider._update_transaction = AsyncMock(return_value={"success": True})
        link_result = MagicMock(
            errors=None,
            payment_link=MagicMock(url="https://square.link/sub", id="link_1", order_id="order_1"),
        )
        provider.client.checkout.payment_links.create = MagicMock(return_value=link_result)
        await provider._create_subscription_link("u1", {
            "subscription_plan_variation_id": "var_1", "idempotency_key": "key-1",
        })
        ref = provider._save_transaction.call_args.args[0]["payment_meta"]["kirak_ref"]
        sent = provider.client.checkout.payment_links.create.call_args.kwargs["idempotency_key"]
        assert sent == provider._gateway_idempotency_key("subscription_link", ref, {"idempotency_key": "key-1"})


class TestCancelSubscription:
    async def test_schedules_cancellation(self):
        provider = _make_provider()
        fake_result = MagicMock(errors=None, subscription=MagicMock(id="sub_1", status="active"))
        provider.client.subscriptions.cancel = MagicMock(return_value=fake_result)
        result = await provider.cancel_subscription({"subscription_id": "sub_1"})
        provider.client.subscriptions.cancel.assert_called_once_with("sub_1")
        assert result["status"] == "success"
        assert result["data"] == {"subscription_id": "sub_1", "status": "active"}

    async def test_result_errors_raises(self):
        provider = _make_provider()
        fake_result = MagicMock(errors=["nope"])
        provider.client.subscriptions.cancel = MagicMock(return_value=fake_result)
        with pytest.raises(KirakException) as ei:
            await provider.cancel_subscription({"subscription_id": "sub_1"})
        assert ei.value.code == "SQUARE_ERROR"

    async def test_square_api_error_raises(self):
        provider = _make_provider()
        provider.client.subscriptions.cancel = MagicMock(side_effect=ApiError(status_code=400, body="bad"))
        with pytest.raises(KirakException) as ei:
            await provider.cancel_subscription({"subscription_id": "sub_1"})
        assert ei.value.code == "SQUARE_ERROR"


class TestUpdateSubscription:
    async def test_swaps_the_plan(self):
        provider = _make_provider()
        fake_result = MagicMock(errors=None, subscription=MagicMock(id="sub_1", status="active"))
        provider.client.subscriptions.swap_plan = MagicMock(return_value=fake_result)
        result = await provider.update_subscription({"subscription_id": "sub_1", "new_plan_id": "var_new"})
        provider.client.subscriptions.swap_plan.assert_called_once_with("sub_1", new_plan_variation_id="var_new")
        assert result["status"] == "success"
        assert result["data"] == {"subscription_id": "sub_1", "status": "active"}

    async def test_square_api_error_raises(self):
        provider = _make_provider()
        provider.client.subscriptions.swap_plan = MagicMock(side_effect=ApiError(status_code=400, body="bad"))
        with pytest.raises(KirakException) as ei:
            await provider.update_subscription({"subscription_id": "sub_1", "new_plan_id": "var_new"})
        assert ei.value.code == "SQUARE_ERROR"


class TestPauseSubscription:
    async def test_pauses_the_subscription(self):
        provider = _make_provider()
        fake_result = MagicMock(errors=None, subscription=MagicMock(id="sub_1", status="paused"))
        provider.client.subscriptions.pause = MagicMock(return_value=fake_result)
        result = await provider.pause_subscription({"subscription_id": "sub_1"})
        provider.client.subscriptions.pause.assert_called_once_with("sub_1")
        assert result["status"] == "success"
        assert result["data"] == {"subscription_id": "sub_1", "status": "paused"}

    async def test_square_api_error_raises(self):
        provider = _make_provider()
        provider.client.subscriptions.pause = MagicMock(side_effect=ApiError(status_code=400, body="bad"))
        with pytest.raises(KirakException) as ei:
            await provider.pause_subscription({"subscription_id": "sub_1"})
        assert ei.value.code == "SQUARE_ERROR"


def _square_get(status="ACTIVE", actions=()):
    subscription = SimpleNamespace(id="sub_1", status=status, actions=list(actions))
    return MagicMock(errors=None, subscription=subscription)


class TestResumeSubscription:
    """Resume un-pauses, and deletes a scheduled CANCEL action."""

    async def test_a_paused_subscription_resumes(self):
        provider = _make_provider()
        provider.client.subscriptions.get = MagicMock(return_value=_square_get(status="PAUSED"))
        provider.client.subscriptions.resume = MagicMock(
            return_value=MagicMock(errors=None, subscription=SimpleNamespace(id="sub_1", status="active")))
        result = await provider.resume_subscription({"subscription_id": "sub_1"})
        provider.client.subscriptions.get.assert_called_once_with("sub_1", include="actions")
        provider.client.subscriptions.resume.assert_called_once_with("sub_1")
        assert result["data"] == {"subscription_id": "sub_1", "status": "active", "undid": ["pause"]}

    async def test_a_scheduled_cancel_is_deleted_and_recorded(self):
        provider = _make_provider()
        cancel = SimpleNamespace(id="act_1", type="CANCEL")
        other = SimpleNamespace(id="act_2", type="SWAP_PLAN")
        provider.client.subscriptions.get = MagicMock(return_value=_square_get(actions=[other, cancel]))
        provider.client.subscriptions.delete_action = MagicMock(return_value=MagicMock(errors=None))
        result = await provider.resume_subscription({"subscription_id": "sub_1"})
        provider.client.subscriptions.delete_action.assert_called_once_with("sub_1", "act_1")
        assert result["data"]["undid"] == ["scheduled_cancel"]
        provider._kirak_update.assert_awaited_once_with(
            "subscriptions", where={"subscription_id": "sub_1", "payment_service": "square"},
            data={"cancel_at_period_end": False})

    async def test_an_ended_subscription_is_refused(self):
        provider = _make_provider()
        provider.client.subscriptions.get = MagicMock(return_value=_square_get(status="CANCELED"))
        with pytest.raises(KirakException) as ei:
            await provider.resume_subscription({"subscription_id": "sub_1"})
        assert ei.value.code == "SUBSCRIPTION_ENDED"

    async def test_square_api_error_raises(self):
        provider = _make_provider()
        provider.client.subscriptions.get = MagicMock(side_effect=ApiError(status_code=400, body="bad"))
        with pytest.raises(KirakException) as ei:
            await provider.resume_subscription({"subscription_id": "sub_1"})
        assert ei.value.code == "SQUARE_ERROR"

    async def test_a_cancel_is_recorded_at_once(self):
        provider = _make_provider()
        provider.client.subscriptions.cancel = MagicMock(
            return_value=MagicMock(errors=None, subscription=SimpleNamespace(id="sub_1", status="active")))
        await provider.cancel_subscription({"subscription_id": "sub_1"})
        provider._kirak_update.assert_awaited_once_with(
            "subscriptions", where={"subscription_id": "sub_1", "payment_service": "square"},
            data={"cancel_at_period_end": True})

    async def test_the_updated_event_reads_canceled_date(self):
        provider = _make_provider()
        provider._kirak_fetch = AsyncMock(side_effect=[[{"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007"}], [{"subscription_id": "sub_1"}]] * 2)
        provider._update_transaction = AsyncMock()
        await provider._on_subscription_updated({"id": "sub_1", "status": "ACTIVE", "canceled_date": "2026-12-04"})
        assert provider._kirak_update.await_args.kwargs["data"]["cancel_at_period_end"] is True
        await provider._on_subscription_updated({"id": "sub_1", "status": "ACTIVE"})
        assert provider._kirak_update.await_args.kwargs["data"]["cancel_at_period_end"] is False


class TestGetDispute:
    async def test_retrieves_dispute_by_id(self):
        provider = _make_provider()
        fake_dispute = MagicMock(id="disp_1", state="EVIDENCE_REQUIRED")
        fake_dispute.__dict__.update({"id": "disp_1", "state": "EVIDENCE_REQUIRED"})
        fake_result = MagicMock(errors=None, dispute=fake_dispute)
        provider.client.disputes.get = MagicMock(return_value=fake_result)
        result = await provider.get_dispute({"dispute_id": "disp_1"})
        provider.client.disputes.get.assert_called_once_with("disp_1")
        assert result["status"] == "success"
        assert result["data"]["dispute_id"] == "disp_1"
        assert result["data"]["status"] == "EVIDENCE_REQUIRED"

    async def test_result_errors_raises(self):
        provider = _make_provider()
        fake_result = MagicMock(errors=["nope"])
        provider.client.disputes.get = MagicMock(return_value=fake_result)
        with pytest.raises(KirakException) as ei:
            await provider.get_dispute({"dispute_id": "disp_1"})
        assert ei.value.code == "SQUARE_ERROR"

    async def test_square_api_error_raises(self):
        provider = _make_provider()
        provider.client.disputes.get = MagicMock(side_effect=ApiError(status_code=400, body="bad"))
        with pytest.raises(KirakException) as ei:
            await provider.get_dispute({"dispute_id": "disp_1"})
        assert ei.value.code == "SQUARE_ERROR"


class TestSubmitDisputeEvidence:
    async def test_creates_evidence_then_submits(self):
        provider = _make_provider()
        create_result = MagicMock(errors=None)
        submit_result = MagicMock(errors=None, dispute=MagicMock(id="disp_1", state="EVIDENCE_REQUIRED"))
        provider.client.disputes.create_evidence_text = MagicMock(return_value=create_result)
        provider.client.disputes.submit_evidence = MagicMock(return_value=submit_result)
        result = await provider.submit_dispute_evidence({
            "dispute_id": "disp_1", "evidence": {"evidence_text": "tracking: 123", "evidence_type": "TRACKING_NUMBER"},
        })
        provider.client.disputes.create_evidence_text.assert_called_once()
        call_kwargs = provider.client.disputes.create_evidence_text.call_args.kwargs
        assert call_kwargs["evidence_text"] == "tracking: 123"
        assert call_kwargs["evidence_type"] == "TRACKING_NUMBER"
        assert call_kwargs["idempotency_key"]
        provider.client.disputes.submit_evidence.assert_called_once_with("disp_1")
        assert result["status"] == "success"
        assert result["data"] == {"dispute_id": "disp_1", "status": "EVIDENCE_REQUIRED"}

    async def test_create_evidence_errors_raises_without_submitting(self):
        provider = _make_provider()
        create_result = MagicMock(errors=["nope"])
        provider.client.disputes.create_evidence_text = MagicMock(return_value=create_result)
        provider.client.disputes.submit_evidence = MagicMock()
        with pytest.raises(KirakException) as ei:
            await provider.submit_dispute_evidence({"dispute_id": "disp_1", "evidence": {"evidence_text": "x"}})
        assert ei.value.code == "SQUARE_ERROR"
        provider.client.disputes.submit_evidence.assert_not_called()

    async def test_square_api_error_raises(self):
        provider = _make_provider()
        provider.client.disputes.create_evidence_text = MagicMock(side_effect=ApiError(status_code=400, body="bad"))
        with pytest.raises(KirakException) as ei:
            await provider.submit_dispute_evidence({"dispute_id": "disp_1", "evidence": {"evidence_text": "x"}})
        assert ei.value.code == "SQUARE_ERROR"


class TestVerifyWebhook:
    async def test_missing_signature_key_raises(self):
        provider = _make_provider()
        provider.webhook_signature_key = ""
        with pytest.raises(KirakException) as ei:
            await provider._verify_webhook(b"{}", "sig")
        assert ei.value.status_code == 500

    async def test_missing_notification_url_raises(self):
        provider = _make_provider()
        provider.webhook_notification_url = ""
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
            await provider._verify_webhook(b'{"type": "payment.created"}', "wrong")
        assert ei.value.status_code == 400

    async def test_invalid_json_raises(self):
        import base64
        import hashlib
        import hmac

        provider = _make_provider()
        payload = b"not-json"
        message = provider.webhook_notification_url.encode("utf-8") + payload
        sig = base64.b64encode(
            hmac.new(provider.webhook_signature_key.encode("utf-8"), message, hashlib.sha256).digest()
        ).decode("utf-8")
        with pytest.raises(KirakException) as ei:
            await provider._verify_webhook(payload, sig)
        assert ei.value.status_code == 400


class TestHandleWebhook:
    async def test_invalid_signature_raises(self):
        provider = _make_provider()
        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook({"payload": b'{"type": "x"}', "signature": "bad"})
        assert ei.value.status_code == 400

    async def test_success_returns_envelope_with_event_type(self):
        import base64
        import hashlib
        import hmac
        import json

        provider = _make_provider()
        payload = json.dumps({"type": "unhandled.event", "data": {}}).encode()
        message = provider.webhook_notification_url.encode("utf-8") + payload
        sig = base64.b64encode(
            hmac.new(provider.webhook_signature_key.encode("utf-8"), message, hashlib.sha256).digest()
        ).decode("utf-8")
        result = await provider.handle_webhook({"payload": payload, "signature": sig})
        assert result["status"] == "success"
        assert result["data"]["event_type"] == "unhandled.event"

    async def test_dispatch_failure_raises_instead_of_success(self):
        """A reachable event-handler failure (the database failing while a refund is
        looked up) must raise KirakException, so Square retries, not be wrapped in
        create_success_response."""
        import base64
        import hashlib
        import hmac
        import json

        provider = _make_provider()
        provider._kirak_fetch = AsyncMock(side_effect=RuntimeError("database unavailable"))
        provider._kirak_event_already_processed = AsyncMock(return_value=False)
        payload = json.dumps({
            "type": "refund.created",
            "data": {"object": {"refund": {"id": "r1", "payment_id": "p1"}}},
        }).encode()
        message = provider.webhook_notification_url.encode("utf-8") + payload
        sig = base64.b64encode(
            hmac.new(provider.webhook_signature_key.encode("utf-8"), message, hashlib.sha256).digest()
        ).decode("utf-8")
        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook({"payload": payload, "signature": sig})
        assert ei.value.code == "WEBHOOK_EVENT_PROCESSING_FAILED"
        assert "database unavailable" in ei.value.message

    async def test_a_payment_of_other_square_traffic_is_acknowledged(self):
        """A POS sale on the same seller account is not Kirak's: acknowledged, not a 500
        that Square would retry for days."""
        provider = _make_provider()
        provider._kirak_fetch = AsyncMock(return_value=[])
        result = await provider._on_payment_created({"id": "P1", "status": "APPROVED", "order_id": "pos_order"})
        assert result["already_processed"] is True

    async def test_an_order_with_a_foreign_reference_id_touches_nothing(self):
        provider = _make_provider()
        provider._kirak_fetch = AsyncMock(return_value=[])
        provider.update_unless_settled = AsyncMock()
        result = await provider._on_order_updated({"id": "O9", "reference_id": "INV-7", "state": "CANCELED"})
        assert result["already_processed"] is True
        provider.update_unless_settled.assert_not_awaited()

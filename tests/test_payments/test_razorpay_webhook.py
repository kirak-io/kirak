"""Tests for Razorpay webhook signature verification (HMAC-SHA256)."""
import hashlib
import hmac
import json
import time

import pytest

razorpay = pytest.importorskip("razorpay", reason="razorpay not installed")

from kirak.core.exceptions import KirakException


@pytest.fixture()
def secret() -> str:
    return "test_razorpay_webhook_secret"


@pytest.fixture()
def razorpay_provider(secret):
    from kirak.payments.services.razorpay import RazorpayProvider
    return RazorpayProvider(config={
        "key_id": "rzp_test_fakeid",
        "key_secret": "fake_secret",
        "webhook_secret": secret,
    })


def _make_signature(secret: str, payload: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


class TestRazorpayWebhookVerification:
    async def test_valid_hmac_returns_success(self, razorpay_provider, secret):
        payload = json.dumps({"event": "payment.captured", "payload": {}}).encode()
        sig = _make_signature(secret, payload)
        result = await razorpay_provider._verify_webhook(payload, sig)
        assert result["event"]["type"] == "payment.captured"

    async def test_wrong_signature_returns_400(self, razorpay_provider):
        payload = json.dumps({"event": "payment.captured", "payload": {}}).encode()
        with pytest.raises(KirakException) as ei:
            await razorpay_provider._verify_webhook(payload, "wrong_signature_value")
        assert ei.value.status_code == 400

    async def test_missing_signature_returns_400(self, razorpay_provider, secret):
        payload = json.dumps({"event": "payment.captured", "payload": {}}).encode()
        with pytest.raises(KirakException) as ei:
            await razorpay_provider._verify_webhook(payload, "")
        assert ei.value.status_code == 400

    async def test_missing_webhook_secret_returns_500(self, secret):
        from kirak.payments.services.razorpay import RazorpayProvider
        provider = RazorpayProvider(config={
            "key_id": "rzp_test_fakeid",
            "key_secret": "fake_secret",
            "webhook_secret": "",
        })
        payload = json.dumps({"event": "payment.captured", "payload": {}}).encode()
        sig = _make_signature(secret, payload)
        with pytest.raises(KirakException) as ei:
            await provider._verify_webhook(payload, sig)
        assert ei.value.status_code == 500

    async def test_tampered_payload_rejected(self, razorpay_provider, secret):
        original = json.dumps({"event": "payment.captured", "payload": {}}).encode()
        tampered = json.dumps({"event": "payment.failed", "payload": {}}).encode()
        sig = _make_signature(secret, original)
        # Signature was computed for original -- tampered payload should fail
        with pytest.raises(KirakException):
            await razorpay_provider._verify_webhook(tampered, sig)

    async def test_event_type_is_normalised(self, razorpay_provider, secret):
        """event['type'] should be set equal to event['event'] after verification."""
        payload = json.dumps({"event": "subscription.activated", "payload": {}}).encode()
        sig = _make_signature(secret, payload)
        result = await razorpay_provider._verify_webhook(payload, sig)
        assert result["event"]["type"] == "subscription.activated"


class TestRazorpayWebhookReplayProtection:
    """Razorpay retries the original payload (with its original created_at) for up to
    24 hours, so there is no time window: repeats and replays are deduplicated on the
    x-razorpay-event-id header instead."""

    async def test_an_hour_old_retry_is_accepted(self, razorpay_provider, secret):
        stale = int(time.time()) - 3600
        payload = json.dumps({"event": "payment.captured", "payload": {}, "created_at": stale}).encode()
        result = await razorpay_provider._verify_webhook(payload, _make_signature(secret, payload))
        assert result["event"]["type"] == "payment.captured"

    async def test_a_repeated_event_id_is_skipped(self, secret, fake_crud):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock

        from kirak.payments.services.razorpay import RazorpayProvider
        provider = RazorpayProvider(
            config={"name": "rzp", "key_id": "rzp_test_x", "key_secret": "s", "webhook_secret": secret},
            payments=SimpleNamespace(_kirak=fake_crud, logger=MagicMock()),
        )
        provider._dispatch_event = AsyncMock(return_value={"success": True, "message": "handled"})
        payload = json.dumps({"event": "payment.captured", "payload": {}}).encode()
        params = {"payload": payload, "signature": _make_signature(secret, payload), "headers": {"X-Razorpay-Event-Id": "evt_1"}}

        await provider.handle_webhook(params)
        again = await provider.handle_webhook(params)

        assert again["data"]["already_processed"] is True
        provider._dispatch_event.assert_awaited_once()


class TestRazorpayRefundDispatch:
    async def test_refund_created_hands_over_the_refund_not_the_payment(self, razorpay_provider):
        from unittest.mock import AsyncMock
        razorpay_provider._on_refund_created = AsyncMock(return_value={"success": True})
        event = {"event": "refund.created", "payload": {
            "refund": {"entity": {"id": "rfnd_1", "payment_id": "pay_1", "amount": 500}},
            "payment": {"entity": {"id": "pay_1"}},
        }}
        await razorpay_provider._dispatch_event(event)
        assert razorpay_provider._on_refund_created.await_args.args[0]["id"] == "rfnd_1"

    async def test_a_refund_without_a_payment_id_touches_nothing(self, razorpay_provider):
        from unittest.mock import AsyncMock
        razorpay_provider._kirak_fetch = AsyncMock()
        result = await razorpay_provider._on_refund_created({"id": "rfnd_1"})
        assert result["already_processed"] is True
        razorpay_provider._kirak_fetch.assert_not_awaited()


def _tracked_provider(secret, fake_crud):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from kirak.payments.services.razorpay import RazorpayProvider
    return RazorpayProvider(
        config={"name": "rzp", "key_id": "rzp_test_x", "key_secret": "s", "webhook_secret": secret},
        payments=SimpleNamespace(_kirak=fake_crud, logger=MagicMock()),
    )


def _signed(secret, event):
    payload = json.dumps(event).encode()
    return {"payload": payload, "signature": _make_signature(secret, payload)}


class TestRazorpayReplayOfOneDelivery:
    async def test_a_body_replayed_under_new_event_ids_runs_once(self, secret, fake_crud):
        """The event id header is not signed; the signed body decides."""
        from unittest.mock import AsyncMock
        provider = _tracked_provider(secret, fake_crud)
        provider._dispatch_event = AsyncMock(return_value={"success": True})
        params = _signed(secret, {"event": "payment.failed", "payload": {}, "created_at": 1})

        await provider.handle_webhook({**params, "headers": {"x-razorpay-event-id": "A"}})
        second = await provider.handle_webhook({**params, "headers": {"x-razorpay-event-id": "B"}})
        third = await provider.handle_webhook(params)

        assert second["data"]["already_processed"] is True
        assert third["data"]["already_processed"] is True
        provider._dispatch_event.assert_awaited_once()


class TestRazorpayLateFailedAttempt:
    async def test_a_failed_attempt_after_capture_leaves_the_payment_completed(self, secret, fake_crud):
        """Razorpay sends payment.failed for each failed attempt, in any order."""
        provider = _tracked_provider(secret, fake_crud)
        fake_crud.rows("transactions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "completed", "transaction_id": "pay_ok",
            "payment_service": "rzp", "amount": 500, "quantity": 1, "currency": "INR",
        })
        failed = {"id": "pay_bad", "notes": {"db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}, "error_code": "BAD_REQUEST_ERROR"}

        result = await provider._dispatch_event({"event": "payment.failed", "payload": {"payment": {"entity": failed}}})

        row = fake_crud.rows("transactions")[0]
        assert (row["payment_status"], row["transaction_id"]) == ("completed", "pay_ok")
        assert result["already_processed"] is True


class TestRazorpayAmountCheck:
    async def test_a_payment_of_another_amount_is_not_completed(self, secret, fake_crud):
        provider = _tracked_provider(secret, fake_crud)
        fake_crud.rows("transactions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "pending", "payment_service": "rzp",
            "amount": 2500, "quantity": 2, "currency": "INR",
        })
        payment = {"id": "pay_1", "notes": {"db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}, "amount": 100, "currency": "INR"}

        result = await provider._dispatch_event({"event": "payment.captured", "payload": {"payment": {"entity": payment}}})

        row = fake_crud.rows("transactions")[0]
        assert row["payment_status"] == "amount_mismatch"
        assert row["transaction_id"] == "pay_1"
        assert (result["expected_amount"], result["paid_amount"]) == (5000, 100)
        assert result["event_type"] == "kirak.payment_amount_mismatch"

    async def test_the_full_amount_completes_with_the_documented_keys(self, secret, fake_crud):
        provider = _tracked_provider(secret, fake_crud)
        fake_crud.rows("transactions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "pending", "payment_service": "rzp",
            "amount": 2500, "quantity": 2, "currency": "INR",
        })
        payment = {"id": "pay_1", "notes": {"db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}, "amount": 5000, "currency": "INR"}

        result = await provider._dispatch_event({"event": "payment.captured", "payload": {"payment": {"entity": payment}}})

        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"
        assert (result["payment_status"], result["user_id"]) == ("completed", 42)


class TestRazorpaySubscriptionEvents:
    async def test_activated_is_handed_the_subscription_not_its_payment(self, secret, fake_crud):
        """subscription.* events carry the payment too."""
        provider = _tracked_provider(secret, fake_crud)
        fake_crud.rows("transactions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "pending", "transaction_id": "sub_1",
            "payment_service": "rzp", "currency": "INR",
        })
        event = {"event": "subscription.activated", "payload": {
            "subscription": {"entity": {"id": "sub_1", "plan_id": "plan_1", "current_end": 1_900_000_000}},
            "payment": {"entity": {"id": "pay_1", "subscription_id": "sub_1"}},
        }}

        await provider._dispatch_event(event)

        assert fake_crud.rows("subscriptions")[0]["subscription_id"] == "sub_1"

    async def test_charged_records_the_payment_of_the_subscription(self, secret, fake_crud):
        from unittest.mock import patch
        provider = _tracked_provider(secret, fake_crud)
        fake_crud.rows("subscriptions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "subscription_id": "sub_1", "user_id": 42, "status": "active", "payment_service": "rzp",
        })
        event = {"event": "subscription.charged", "payload": {
            "subscription": {"entity": {"id": "sub_1"}},
            "payment": {"entity": {"id": "pay_1", "amount": 999, "currency": "INR"}},
        }}

        with patch.object(provider.client.subscription, "fetch", return_value={}):
            await provider._dispatch_event(event)

        renewal = [t for t in fake_crud.rows("transactions") if t.get("transaction_type") == "subscription_renewal"]
        assert renewal[0]["transaction_id"] == "pay_1"

    async def test_cancelling_a_subscription_kirak_did_not_start_reports_nothing(self, secret, fake_crud):
        """An app downgrading on subscription_cancelled must not act on a stranger's."""
        from kirak.payments.providers.base import FOREIGN_RESULT
        provider = _tracked_provider(secret, fake_crud)
        event = {"event": "subscription.cancelled", "payload": {"subscription": {"entity": {"id": "sub_other"}}}}
        assert await provider._dispatch_event(event) == FOREIGN_RESULT

    async def test_activation_leaves_the_first_payment_pending(self, secret, fake_crud):
        """'active' is not a payment status; the first charge completes the row."""
        provider = _tracked_provider(secret, fake_crud)
        fake_crud.rows("transactions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "pending", "transaction_id": "sub_1",
            "payment_service": "rzp", "currency": "INR",
        })
        event = {"event": "subscription.activated", "payload": {
            "subscription": {"entity": {"id": "sub_1", "plan_id": "plan_1", "current_end": 1_900_000_000}},
        }}

        await provider._dispatch_event(event)

        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_the_first_charge_completes_the_initiate_row(self, secret, fake_crud):
        from unittest.mock import patch
        provider = _tracked_provider(secret, fake_crud)
        fake_crud.rows("transactions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "pending", "transaction_id": "sub_1",
            "payment_service": "rzp", "amount": 999, "quantity": 1, "currency": "INR",
        })
        fake_crud.rows("subscriptions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "subscription_id": "sub_1", "user_id": 42, "status": "active", "payment_service": "rzp",
        })
        event = {"event": "subscription.charged", "payload": {
            "subscription": {"entity": {"id": "sub_1"}},
            "payment": {"entity": {"id": "pay_1", "subscription_id": "sub_1", "amount": 999, "currency": "INR"}},
        }}

        with patch.object(provider.client.subscription, "fetch", return_value={}):
            result = await provider._dispatch_event(event)

        [row] = fake_crud.rows("transactions")
        assert (row["payment_status"], row["transaction_id"]) == ("completed", "pay_1")
        assert result["event_type"] == "payment.captured"

    async def test_a_later_charge_is_a_renewal_of_the_completed_subscription(self, secret, fake_crud):
        from unittest.mock import patch
        provider = _tracked_provider(secret, fake_crud)
        fake_crud.rows("transactions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "completed", "transaction_id": "pay_1",
            "payment_service": "rzp", "amount": 999, "quantity": 1, "currency": "INR",
        })
        fake_crud.rows("subscriptions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "subscription_id": "sub_1", "user_id": 42, "status": "active", "payment_service": "rzp",
        })
        event = {"event": "subscription.charged", "payload": {
            "subscription": {"entity": {"id": "sub_1"}},
            "payment": {"entity": {"id": "pay_2", "subscription_id": "sub_1", "amount": 999, "currency": "INR"}},
        }}

        with patch.object(provider.client.subscription, "fetch", return_value={}):
            await provider._dispatch_event(event)

        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"
        renewal = [t for t in fake_crud.rows("transactions") if t.get("transaction_type") == "subscription_renewal"]
        assert renewal[0]["transaction_id"] == "pay_2"

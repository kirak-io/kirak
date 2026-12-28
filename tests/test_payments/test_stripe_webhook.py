"""Tests for Stripe webhook signature verification."""
import hashlib
import hmac
import json
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException
from kirak.payments.payments import Payments
from kirak.payments.services.stripe import StripeProvider

WEBHOOK_SECRET = "whsec_test_secret_123"


def signed(payload: bytes, secret: str = WEBHOOK_SECRET) -> str:
    timestamp = int(time.time())
    digest = hmac.new(secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


@pytest.fixture()
def stripe_provider():
    from kirak.payments.services.stripe import StripeProvider
    return StripeProvider(config={
        "secret_key": "sk_test_fake_key",
        "webhook_secret": WEBHOOK_SECRET,
    })


@pytest.fixture()
def stripe_provider_no_secret():
    from kirak.payments.services.stripe import StripeProvider
    return StripeProvider(config={
        "secret_key": "sk_test_fake_key",
        "webhook_secret": "",
    })


class TestStripeWebhookVerification:
    async def test_valid_signature_returns_success(self, stripe_provider):
        fake_event = {
            "type": "checkout.session.completed",
            "data": {"object": {"id": "cs_test_123"}},
        }
        payload = json.dumps(fake_event).encode()
        result = await stripe_provider._verify_webhook(payload, signed(payload))
        assert result["event"] == fake_event

    async def test_invalid_signature_returns_400(self, stripe_provider):
        payload = b'{"type":"test"}'
        with pytest.raises(KirakException) as ei:
            await stripe_provider._verify_webhook(payload, signed(payload, "whsec_someone_else"))
        assert ei.value.status_code == 400

    async def test_a_signed_payload_that_is_not_json_returns_400(self, stripe_provider):
        """A genuine sender with a broken body: the signature passes, the parse does not."""
        with pytest.raises(KirakException) as ei:
            await stripe_provider._verify_webhook(b"not-json", signed(b"not-json"))
        assert ei.value.status_code == 400

    async def test_empty_payload_does_not_crash(self, stripe_provider):
        with pytest.raises(KirakException):
            await stripe_provider._verify_webhook(b"", "")


class TestStripeWebhookWithoutSecret:
    async def test_an_event_signed_with_an_empty_key_is_refused(self, stripe_provider_no_secret):
        """An HMAC keyed with "" is one anyone can compute, so it must not verify."""
        payload = json.dumps({"id": "evt_1", "type": "checkout.session.completed", "data": {"object": {}}})
        timestamp = int(time.time())
        forged = hmac.new(b"", f"{timestamp}.{payload}".encode(), hashlib.sha256).hexdigest()

        with pytest.raises(KirakException) as ei:
            await stripe_provider_no_secret.handle_webhook(
                {"payload": payload.encode(), "signature": f"t={timestamp},v1={forged}"}
            )

        assert (ei.value.code, ei.value.status_code) == ("WEBHOOK_SECRET_NOT_CONFIGURED", 500)


class TestStripeHandleWebhook:
    async def test_missing_signature_bubbles_verification_error(self, stripe_provider):
        """handle_webhook passes the signature straight to _verify_webhook."""
        with pytest.raises(KirakException):
            await stripe_provider.handle_webhook(
                {"payload": b'{"type":"test"}', "signature": ""}
            )


def _stub_provider_returning(event_type, customer_id, amount_total):
    """Create an AsyncMock provider that returns an enveloped webhook response."""
    provider = AsyncMock()
    provider.EVENT_MAP = StripeProvider.EVENT_MAP
    provider.handle_webhook = AsyncMock(
        return_value=create_success_response(data={
            "event_type": event_type,
            "customer_id": customer_id,
            "amount_total": amount_total,
        })
    )
    return provider


def _make_payments_with_stripe_provider():
    """Create a Payments instance for testing."""
    return Payments(kirak=None, kirak_instance=None)


class TestWebhookHookPayload:
    async def test_after_webhook_receives_the_enveloped_payload_and_event(self):
        p = _make_payments_with_stripe_provider()
        received = {}

        async def _capture(payload):
            received.update(payload)
            return payload

        p.hooks["payments"] = {"after_webhook": [_capture]}
        p._get_provider = MagicMock(return_value=_stub_provider_returning(
            event_type="checkout.session.completed", customer_id="cus_123", amount_total=1999,
        ))
        await p.handle_webhook({"service": "stripe", "payload": b"{}", "signature": "sig"})

        assert received["status"] == "success"
        assert received["data"]["customer_id"] == "cus_123"
        assert received["data"]["amount_total"] == 1999
        assert received["data"]["event"] == "payment_completed"

    async def test_dispute_created_reports_the_dispute_created_event(self):
        p = _make_payments_with_stripe_provider()
        received = {}

        async def _capture(payload):
            received.update(payload)
            return payload

        p.hooks["payments"] = {"after_webhook": [_capture]}
        p._get_provider = MagicMock(return_value=_stub_provider_returning(
            event_type="charge.dispute.created", customer_id=None, amount_total=None,
        ))
        await p.handle_webhook({"service": "stripe", "payload": b"{}", "signature": "sig"})

        assert received["data"]["event"] == "dispute_created"

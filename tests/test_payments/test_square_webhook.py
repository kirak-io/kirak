"""Tests for Square webhook signature verification (HMAC-SHA256 / Base64)."""
import base64
import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

# Skip the entire module when the square SDK is not installed.
pytest.importorskip("square", reason="square SDK not installed")

from kirak.core.exceptions import KirakException

NOTIFICATION_URL = "https://example.com/webhook/square"
SIGNATURE_KEY = "test_square_signature_key"


def _make_signature(key: str, notification_url: str, payload: bytes) -> str:
    """Compute the expected Square webhook signature."""
    message = notification_url.encode("utf-8") + payload
    digest = hmac.new(key.encode("utf-8"), message, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


@pytest.fixture()
def square_provider():
    # Patch the Square client at the module level so __init__ doesn't make
    # real network calls (the SDK is available but we don't want live API calls).
    with patch("kirak.payments.services.square.Square"):
        from kirak.payments.services.square import SquareProvider
        return SquareProvider(config={
            "access_token": "fake_token",
            "location_id": "fake_location",
            "environment": "sandbox",
            "webhook_signature_key": SIGNATURE_KEY,
            "webhook_notification_url": NOTIFICATION_URL,
        })


@pytest.fixture()
def square_provider_no_key():
    with patch("kirak.payments.services.square.Square"):
        from kirak.payments.services.square import SquareProvider
        return SquareProvider(config={
            "access_token": "fake_token",
            "location_id": "fake_location",
            "environment": "sandbox",
            "webhook_signature_key": "",
            "webhook_notification_url": NOTIFICATION_URL,
        })


@pytest.fixture()
def square_provider_no_url():
    with patch("kirak.payments.services.square.Square"):
        from kirak.payments.services.square import SquareProvider
        return SquareProvider(config={
            "access_token": "fake_token",
            "location_id": "fake_location",
            "environment": "sandbox",
            "webhook_signature_key": SIGNATURE_KEY,
            "webhook_notification_url": "",
        })


class TestSquareWebhookVerification:
    async def test_valid_signature_returns_success(self, square_provider):
        payload = json.dumps({"type": "payment.completed", "data": {}}).encode()
        sig = _make_signature(SIGNATURE_KEY, NOTIFICATION_URL, payload)
        result = await square_provider._verify_webhook(payload, sig)
        assert result["event"]["type"] == "payment.completed"

    async def test_wrong_signature_returns_400(self, square_provider):
        payload = json.dumps({"type": "payment.completed", "data": {}}).encode()
        with pytest.raises(KirakException) as ei:
            await square_provider._verify_webhook(payload, "wrong_signature_value==")
        assert ei.value.status_code == 400

    async def test_missing_signature_returns_400(self, square_provider):
        payload = json.dumps({"type": "payment.completed", "data": {}}).encode()
        with pytest.raises(KirakException) as ei:
            await square_provider._verify_webhook(payload, "")
        assert ei.value.status_code == 400

    async def test_missing_signature_key_returns_500(self, square_provider_no_key):
        payload = json.dumps({"type": "payment.completed", "data": {}}).encode()
        sig = _make_signature(SIGNATURE_KEY, NOTIFICATION_URL, payload)
        with pytest.raises(KirakException) as ei:
            await square_provider_no_key._verify_webhook(payload, sig)
        assert ei.value.status_code == 500

    async def test_missing_notification_url_returns_500(self, square_provider_no_url):
        payload = json.dumps({"type": "payment.completed", "data": {}}).encode()
        sig = _make_signature(SIGNATURE_KEY, NOTIFICATION_URL, payload)
        with pytest.raises(KirakException) as ei:
            await square_provider_no_url._verify_webhook(payload, sig)
        assert ei.value.status_code == 500

    async def test_tampered_payload_rejected(self, square_provider):
        original = json.dumps({"type": "payment.completed", "data": {}}).encode()
        tampered = json.dumps({"type": "refund.created", "data": {}}).encode()
        sig = _make_signature(SIGNATURE_KEY, NOTIFICATION_URL, original)
        with pytest.raises(KirakException) as ei:
            await square_provider._verify_webhook(tampered, sig)
        assert ei.value.status_code == 400

    async def test_invalid_json_payload_returns_400(self, square_provider):
        payload = b"not-valid-json"
        sig = _make_signature(SIGNATURE_KEY, NOTIFICATION_URL, payload)
        with pytest.raises(KirakException) as ei:
            await square_provider._verify_webhook(payload, sig)
        assert ei.value.status_code == 400


class TestSquareWebhookReplayProtection:
    """Square retries the original event (with its original created_at) for up to 3
    days, so there is no time window: repeats and replays are deduplicated on the
    event's event_id instead."""

    async def test_fresh_timestamp_is_accepted(self, square_provider):
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        payload = json.dumps({"type": "payment.completed", "data": {}, "created_at": now}).encode()
        sig = _make_signature(SIGNATURE_KEY, NOTIFICATION_URL, payload)
        result = await square_provider._verify_webhook(payload, sig)
        assert result["event"]["type"] == "payment.completed"

    async def test_an_hour_old_retry_is_accepted(self, square_provider):
        stale = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        payload = json.dumps({"type": "payment.completed", "data": {}, "created_at": stale}).encode()
        sig = _make_signature(SIGNATURE_KEY, NOTIFICATION_URL, payload)
        result = await square_provider._verify_webhook(payload, sig)
        assert result["event"]["type"] == "payment.completed"

    async def test_a_repeated_event_id_is_skipped(self, fake_crud):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock

        from kirak.payments.services.square import SquareProvider
        provider = SquareProvider(config={
            "name": "square", "access_token": "EAAA-test", "location_id": "L1",
            "webhook_signature_key": SIGNATURE_KEY, "webhook_notification_url": NOTIFICATION_URL,
        }, payments=SimpleNamespace(_kirak=fake_crud, logger=MagicMock()))
        provider._dispatch_event = AsyncMock(return_value={"success": True, "message": "handled"})
        payload = json.dumps({"type": "payment.updated", "event_id": "evt_1", "data": {}}).encode()
        params = {"payload": payload, "signature": _make_signature(SIGNATURE_KEY, NOTIFICATION_URL, payload)}

        await provider.handle_webhook(params)
        again = await provider.handle_webhook(params)

        assert again["data"]["already_processed"] is True
        provider._dispatch_event.assert_awaited_once()

    async def test_missing_timestamp_is_accepted(self, square_provider):
        """Backward-compatible: without created_at, freshness cannot be judged, so the
        event is allowed rather than rejected outright."""
        payload = json.dumps({"type": "payment.completed", "data": {}}).encode()
        sig = _make_signature(SIGNATURE_KEY, NOTIFICATION_URL, payload)
        result = await square_provider._verify_webhook(payload, sig)
        assert result["event"]["type"] == "payment.completed"

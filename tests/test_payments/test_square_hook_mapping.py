# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Square webhooks report a payment event only for the payment's final statuses.

payment.created, payment.updated and order.updated all used to fire
after_payment_completed whatever the payment's status, so an APPROVED, PENDING,
CANCELED or FAILED payment ran the fulfilment hook.
"""
import base64
import hashlib
import hmac
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("square", reason="square SDK not installed")

from kirak.core.manifest import PaymentsManifest
from kirak.payments.payments import Payments

KEY = "sig_key"
URL = "https://example.com/webhook/square"


@pytest.fixture(autouse=True)
def _square_secrets(monkeypatch):
    monkeypatch.setenv("KIRAK_PAYMENT_SQUARE_ACCESS_TOKEN", "tok")
    monkeypatch.setenv("KIRAK_PAYMENT_SQUARE_WEBHOOK_SIGNATURE_KEY", KEY)


def _module():
    manifest = PaymentsManifest(
        default_provider="square",
        providers={"square": {"type": "square", "location_id": "L1", "webhook_notification_url": URL}},
    )
    instance = SimpleNamespace(manifest=SimpleNamespace(payments=manifest))
    module = Payments(kirak=MagicMock(), kirak_instance=instance)
    events = []

    async def record(payload):
        events.append(payload["data"]["event"])
        return payload

    module.hooks["payments"] = {"after_webhook": [record]}
    return module, events


def _signed(event):
    body = json.dumps(event).encode()
    digest = hmac.new(KEY.encode(), URL.encode() + body, hashlib.sha256).digest()
    return {"service": "square", "payload": body, "signature": base64.b64encode(digest).decode()}


def _payment_event(event_type, status):
    return {"type": event_type, "data": {"object": {"payment": {"id": "p1", "order_id": "o1", "status": status}}}}


async def _deliver(event):
    """Send one signed Square webhook through Payments; return the events reported."""
    module, events = _module()
    with patch("kirak.payments.services.square.Square"):
        provider = module._get_provider("square")
    provider._on_payment_created = provider._on_payment_updated = provider._on_order_updated = _ok
    result = await module.handle_webhook(_signed(event))
    return events, result


async def _ok(_data):
    return {"success": True}


class TestPaymentStatusDecidesTheEvent:
    @pytest.mark.parametrize("event_type", ["payment.created", "payment.updated"])
    async def test_completed_payment_reports_payment_completed(self, event_type):
        events, _ = await _deliver(_payment_event(event_type, "COMPLETED"))
        assert events == ["payment_completed"]

    @pytest.mark.parametrize("event_type", ["payment.created", "payment.updated"])
    async def test_failed_payment_reports_payment_failed(self, event_type):
        events, _ = await _deliver(_payment_event(event_type, "FAILED"))
        assert events == ["payment_failed"]

    @pytest.mark.parametrize("status", ["APPROVED", "PENDING", "CANCELED"])
    @pytest.mark.parametrize("event_type", ["payment.created", "payment.updated"])
    async def test_unfinished_or_canceled_payment_reports_no_event(self, event_type, status):
        events, _ = await _deliver(_payment_event(event_type, status))
        assert events == [None]

    @pytest.mark.parametrize("state", ["OPEN", "COMPLETED", "CANCELED"])
    async def test_order_updated_reports_no_event(self, state):
        event = {"type": "order.updated", "data": {"object": {"order": {"id": "o1", "state": state}}}}
        events, _ = await _deliver(event)
        assert events == [None]


class TestReportedEventType:
    async def test_result_carries_normalised_and_original_type(self):
        _, result = await _deliver(_payment_event("payment.updated", "COMPLETED"))
        assert result["data"]["event_type"] == "payment.completed"
        assert result["data"]["square_event_type"] == "payment.updated"

    async def test_other_status_keeps_squares_own_type(self):
        _, result = await _deliver(_payment_event("payment.updated", "PENDING"))
        assert result["data"]["event_type"] == "payment.updated"


def test_event_map_has_no_order_or_raw_payment_entries():
    from kirak.payments.services.square import SquareProvider
    for raw in ("payment.created", "payment.updated", "order.updated"):
        assert raw not in SquareProvider.EVENT_MAP

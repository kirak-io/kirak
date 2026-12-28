# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Square refund webhooks: the refund's status decides whether the refund hook runs.

Square sends refund.created when a refund is requested (usually PENDING) and
refund.updated when it settles (COMPLETED, or REJECTED / FAILED). The refund is
nested under data.object.refund. after_refund_completed used to run on
refund.created whatever the status, and the nested refund was never unwrapped,
so the handler could not read its own payload.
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

from tests.test_payments.conftest import FakePayments, with_refunds_table

KEY = "sig_key"
URL = "https://example.com/webhook/square"


class _Engine:
    def __init__(self, status="completed"):
        self.rows = {"0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001": {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "payment_status": status, "transaction_id": "order_1"}}

    async def fetch(self, model, where=None, **options):
        params = {**(where or {}), **options}
        if "id" in params:
            return {"data": [r for r in self.rows.values() if r["id"] == params["id"]]}
        return {"data": [r for r in self.rows.values() if r["transaction_id"] == params.get("transaction_id")]}

    async def update(self, model, where=None, data=None, **options):
        payload = {"where": where or {}, "data": data, **options}
        row = self.rows[payload["where"]["id"]]
        if row["payment_status"] in payload["where"].get("payment_status__not_in", ()):
            return {"data": {"updated_count": 0}}
        row.update(payload["data"])
        return {"data": {"updated_count": 1}}


FakeEngine = with_refunds_table(_Engine)


def _refund_event(event_type, status, **extra):
    # A refund has its own (refund) order; only its payment names the transaction.
    refund = {"id": "rf_1", "order_id": "refund_order_1", "payment_id": "p1", "status": status,
              "amount_money": {"amount": 500, "currency": "GBP"}, **extra}
    return {"type": event_type, "data": {"object": {"refund": refund}}}


def _paid_through_order(provider, order_id="order_1"):
    """The refunded payment p1 belongs to order_id (the row holds the checkout's order)."""
    provider.client.payments.get.return_value = SimpleNamespace(payment=SimpleNamespace(order_id=order_id, reference_id=None))
    return provider


def _provider(engine):
    with patch("kirak.payments.services.square.Square"):
        from kirak.payments.services.square import SquareProvider
        provider = SquareProvider(config={"access_token": "t", "location_id": "L1"}, payments=FakePayments(engine))
    return _paid_through_order(provider)


def _hook(result, raw_type):
    from kirak.payments.services.square import SquareProvider
    return SquareProvider.EVENT_MAP.get(result.get("event_type", raw_type))


class TestRefundStatusDecidesTheHook:
    @pytest.mark.parametrize("event_type", ["refund.created", "refund.updated"])
    async def test_completed_refund_marks_the_transaction_refunded(self, event_type):
        engine = FakeEngine()
        provider = _provider(engine)
        event = _refund_event(event_type, "COMPLETED")
        result = await provider._dispatch_event(event)
        assert result["success"] is True
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "refunded"
        assert provider._hook_event_type(event) == "refund.completed"

    @pytest.mark.parametrize("status", ["PENDING", "REJECTED", "FAILED"])
    @pytest.mark.parametrize("event_type", ["refund.created", "refund.updated"])
    async def test_unfinished_or_failed_refund_changes_nothing_and_fires_no_hook(self, event_type, status):
        engine = FakeEngine()
        provider = _provider(engine)
        event = _refund_event(event_type, status)
        result = await provider._dispatch_event(event)
        assert result["success"] is True
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "completed"
        assert _hook({"event_type": provider._hook_event_type(event)}, event_type) is None

    async def test_pending_then_completed_fires_once(self):
        engine = FakeEngine()
        provider = _provider(engine)
        created = _refund_event("refund.created", "PENDING")
        updated = _refund_event("refund.updated", "COMPLETED")
        await provider._dispatch_event(created)
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "completed"
        await provider._dispatch_event(updated)
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "refunded"
        assert _hook({"event_type": provider._hook_event_type(created)}, "refund.created") is None
        assert _hook({"event_type": provider._hook_event_type(updated)}, "refund.updated") == "refund_completed"

    async def test_a_refund_of_a_payment_kirak_did_not_take_is_acknowledged(self):
        """A refund of a POS sale on the account is not Kirak's: no 500, no event."""
        provider = _paid_through_order(_provider(FakeEngine()), order_id="pos_order")
        result = await provider._dispatch_event(_refund_event("refund.updated", "COMPLETED"))
        assert result["already_processed"] is True


# ---------------------------------------------------------------- through Payments.handle_webhook
@pytest.fixture(autouse=True)
def _square_secrets(monkeypatch):
    monkeypatch.setenv("KIRAK_PAYMENT_SQUARE_ACCESS_TOKEN", "tok")
    monkeypatch.setenv("KIRAK_PAYMENT_SQUARE_WEBHOOK_SIGNATURE_KEY", KEY)


def _signed(event):
    body = json.dumps(event).encode()
    digest = hmac.new(KEY.encode(), URL.encode() + body, hashlib.sha256).digest()
    return {"service": "square", "payload": body, "signature": base64.b64encode(digest).decode()}


async def _deliver(engine, event):
    manifest = PaymentsManifest(
        default_provider="square",
        providers={"square": {"type": "square", "location_id": "L1", "webhook_notification_url": URL}},
    )
    module = Payments(kirak=MagicMock(), kirak_instance=SimpleNamespace(manifest=SimpleNamespace(payments=manifest)))
    events = []

    async def record(payload):
        events.append(payload["data"]["event"])
        return payload

    module.hooks["payments"] = {"after_webhook": [record]}
    with patch("kirak.payments.services.square.Square"):
        provider = module._get_provider("square")
    provider.payments = FakePayments(engine)
    _paid_through_order(provider)
    result = await module.handle_webhook(_signed(event))
    return events, result


class TestRefundEventEndToEnd:
    async def test_pending_refund_reports_no_event(self):
        events, _ = await _deliver(FakeEngine(), _refund_event("refund.created", "PENDING"))
        assert events == [None]

    async def test_completed_refund_reports_refund_completed(self):
        events, result = await _deliver(FakeEngine(), _refund_event("refund.updated", "COMPLETED"))
        assert events == ["refund_completed"]
        assert result["data"]["event_type"] == "refund.completed"
        assert result["data"]["square_event_type"] == "refund.updated"

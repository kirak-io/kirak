# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Tests for StripeProvider's charge.dispute.created / charge.dispute.closed handlers."""
from tests.test_payments.conftest import FakePayments


class FakeEngine:
    def __init__(self):
        self.rows = {}

    async def update(self, model, where=None, data=None, **options):
        payload = {"where": where or {}, "data": data, **options}
        self.rows[payload["where"]["id"]].update(payload["data"])
        return {"data": {"updated_count": 1}}

    async def fetch(self, model, where=None, **options):
        params = {**(where or {}), **options}
        if "id" in params:
            return {"data": [r for r in self.rows.values() if r["id"] == params["id"]]}
        tid = params.get("transaction_id")
        return {"data": [r for r in self.rows.values() if r.get("transaction_id") == tid]}


def _provider(engine):
    from kirak.payments.services.stripe import StripeProvider
    provider = StripeProvider(config={"secret_key": "sk_test_fake_key"})
    provider.payments = FakePayments(engine)
    return provider


def _engine_with_payment():
    engine = FakeEngine()
    engine.rows[1] = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "payment_status": "completed", "transaction_id": "pi_real_123"}
    return engine


def _dispute_event(dispute_id="dp_1", pi_id="pi_real_123", reason="fraudulent", status="warning_needs_response"):
    return {"id": dispute_id, "charge": "ch_1", "payment_intent": pi_id, "reason": reason, "status": status}


class TestDisputeCreated:
    async def test_reports_the_dispute_and_leaves_the_payment_as_it_is(self):
        """As on every provider: a DISPUTED row is not settled, so a late completion would rewrite it."""
        engine = _engine_with_payment()
        result = await _provider(engine)._on_dispute_created(_dispute_event())
        assert (result["success"], result["dispute_id"], result["dispute_status"]) == (True, "dp_1", "warning_needs_response")
        assert result["transaction_id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"
        assert engine.rows[1]["payment_status"] == "completed"

    async def test_missing_payment_intent_is_not_ours(self):
        engine = _engine_with_payment()
        result = await _provider(engine)._on_dispute_created({"id": "dp_1", "charge": "ch_1"})
        assert result["already_processed"] is True  # Acknowledged, not a 500

    async def test_no_matching_transaction_is_not_ours(self):
        engine = FakeEngine()
        result = await _provider(engine)._on_dispute_created(_dispute_event(pi_id="pi_unknown"))
        assert result["already_processed"] is True  # Acknowledged, not a 500


class TestDisputeClosed:
    async def test_a_closed_dispute_reports_its_outcome_and_leaves_the_payment(self):
        for status in ("lost", "won"):
            engine = _engine_with_payment()
            result = await _provider(engine)._on_dispute_closed(_dispute_event(status=status))
            assert (result["success"], result["dispute_status"]) == (True, status)
            assert engine.rows[1]["payment_status"] == "completed"

    async def test_missing_payment_intent_is_not_ours(self):
        engine = _engine_with_payment()
        result = await _provider(engine)._on_dispute_closed({"id": "dp_1", "charge": "ch_1", "status": "lost"})
        assert result["already_processed"] is True  # Acknowledged, not a 500

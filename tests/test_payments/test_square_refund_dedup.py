"""Square refund webhook dedup: refund.created and refund.updated can both
report the same refund COMPLETED, and either can also be redelivered outright."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tests.test_payments.conftest import FakePayments, with_refunds_table

pytest.importorskip("square", reason="square SDK not installed")


class _Engine:
    def __init__(self):
        self.rows = {"0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001": {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "payment_status": "completed", "transaction_id": "order_1"}}

    async def fetch(self, model, where=None, **options):
        params = {**(where or {}), **options}
        if "id" in params:
            return {"data": [r for r in self.rows.values() if r["id"] == params["id"]]}
        return {"data": [r for r in self.rows.values() if r["transaction_id"] == params.get("transaction_id")]}

    async def update(self, model, where=None, data=None, **options):
        payload = {"where": where or {}, "data": data, **options}
        self.rows[payload["where"]["id"]].update(payload["data"])
        return {"data": {"updated_count": 1}}


FakeEngine = with_refunds_table(_Engine)


def _provider(engine):
    with patch("kirak.payments.services.square.Square"):
        from kirak.payments.services.square import SquareProvider
        provider = SquareProvider(config={"access_token": "t", "location_id": "L1"}, payments=FakePayments(engine))
    # The refunded payment p1 belongs to the checkout's order, which the row holds.
    provider.client.payments.get.return_value = SimpleNamespace(
        payment=SimpleNamespace(order_id="order_1", reference_id=None),
    )
    return provider


def _refund(refund_id="rf_1", status="COMPLETED"):
    # A refund has its own (refund) order; only its payment names the transaction.
    return {"id": refund_id, "order_id": f"refund_order_{refund_id}", "payment_id": "p1", "status": status,
            "amount_money": {"amount": 500, "currency": "GBP"}}


class TestSquareRefundDedup:
    async def test_first_completed_refund_is_recorded(self):
        engine = FakeEngine()

        result = await _provider(engine)._on_refund(_refund())

        assert "already_processed" not in result
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "refunded"
        [entry] = engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["refunded_meta"]["refunds"]
        assert (entry["id"], entry["amount"]) == ("rf_1", 500)

    async def test_created_then_updated_both_completed_fires_once(self):
        """The double-event case: two different Square
        event ids (refund.created, refund.updated) for the same refund."""
        engine = FakeEngine()
        provider = _provider(engine)

        first = await provider._on_refund(_refund())
        engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] = "SENTINEL"
        second = await provider._on_refund(_refund())

        assert "already_processed" not in first
        assert second["already_processed"] is True
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "SENTINEL"

    async def test_redelivery_of_the_same_event_is_also_skipped(self):
        engine = FakeEngine()
        provider = _provider(engine)

        await provider._on_refund(_refund(refund_id="rf_2"))
        engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] = "SENTINEL"
        result = await provider._on_refund(_refund(refund_id="rf_2"))

        assert result["already_processed"] is True
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "SENTINEL"

    async def test_a_different_refund_id_is_not_a_repeat(self):
        engine = FakeEngine()
        provider = _provider(engine)

        first = await provider._on_refund(_refund(refund_id="rf_a"))
        second = await provider._on_refund(_refund(refund_id="rf_b"))

        assert "already_processed" not in first
        assert "already_processed" not in second
        assert [r["id"] for r in engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["refunded_meta"]["refunds"]] == ["rf_a", "rf_b"]

    async def test_a_non_completed_status_records_nothing(self):
        """PENDING/REJECTED/FAILED must not record anything -- the eventual COMPLETED
        delivery for the same refund id still needs to run."""
        engine = FakeEngine()
        provider = _provider(engine)

        await provider._on_refund(_refund(refund_id="rf_3", status="PENDING"))
        assert "refunded_meta" not in engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]

        result = await provider._on_refund(_refund(refund_id="rf_3", status="COMPLETED"))
        assert "already_processed" not in result
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "refunded"

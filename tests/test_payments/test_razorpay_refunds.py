"""Tests for Razorpay refund webhook handling: recording and dedup."""
import pytest

from tests.test_payments.conftest import FakePayments, with_refunds_table

razorpay = pytest.importorskip("razorpay", reason="razorpay not installed")


class _Engine:
    def __init__(self):
        self.rows = {"0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001": {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "payment_status": "completed", "transaction_id": "pay_real_1"}}

    async def fetch(self, model, where=None, **options):
        params = {**(where or {}), **options}
        if "id" in params:
            return {"data": [r for r in self.rows.values() if r["id"] == params["id"]]}
        tid = params.get("transaction_id")
        return {"data": [r for r in self.rows.values() if r.get("transaction_id") == tid]}

    async def update(self, model, where=None, data=None, **options):
        payload = {"where": where or {}, "data": data, **options}
        self.rows[payload["where"]["id"]].update(payload["data"])
        return {"data": {"updated_count": 1}}


FakeEngine = with_refunds_table(_Engine)


def _provider(engine):
    from kirak.payments.services.razorpay import RazorpayProvider
    provider = RazorpayProvider(config={"key_id": "rzp_test_fakeid", "key_secret": "fake_secret"})
    provider.payments = FakePayments(engine)
    return provider


def _refund(refund_id="rfnd_1", payment_id="pay_real_1", amount=500):
    return {"id": refund_id, "payment_id": payment_id, "amount": amount, "status": "processed"}


class TestRazorpayRefunds:
    async def test_first_delivery_marks_refunded_and_records_the_refund(self):
        engine = FakeEngine()

        result = await _provider(engine)._on_refund_created(_refund())

        assert result["success"] is True
        assert "already_processed" not in result
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "refunded"
        [entry] = engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["refunded_meta"]["refunds"]
        assert (entry["id"], entry["amount"]) == ("rfnd_1", 500)

    async def test_repeat_delivery_is_skipped(self):
        engine = FakeEngine()
        provider = _provider(engine)

        await provider._on_refund_created(_refund())
        engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] = "SENTINEL"
        result = await provider._on_refund_created(_refund())

        assert result["success"] is True
        assert result["already_processed"] is True
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "SENTINEL"

    async def test_a_different_refund_id_is_not_a_repeat(self):
        engine = FakeEngine()
        provider = _provider(engine)

        first = await provider._on_refund_created(_refund(refund_id="rfnd_1"))
        second = await provider._on_refund_created(_refund(refund_id="rfnd_2"))

        assert "already_processed" not in first
        assert "already_processed" not in second

    async def test_the_payment_id_stays_on_the_row_so_a_later_refund_finds_it(self):
        """The old write blanked transaction_id, so a second partial refund found no row."""
        engine = FakeEngine()
        provider = _provider(engine)

        await provider._on_refund_created(_refund(refund_id="rfnd_1"))
        result = await provider._on_refund_created(_refund(refund_id="rfnd_2"))

        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["transaction_id"] == "pay_real_1"
        assert result["message"] == "Refund recorded"

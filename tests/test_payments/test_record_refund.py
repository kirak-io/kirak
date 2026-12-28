"""Tests for PaymentProvider._record_refund: each refund is a payments_refunds row, the
transaction's status and refunded_meta summary follow from them, and a repeat of the
same refund id is skipped."""
import asyncio

import pytest

from kirak.core.exceptions import KirakException
from kirak.payments.providers.base import PaymentProvider
from tests.test_payments.conftest import FakeCrud, FakePayments


class CountingCrud(FakeCrud):
    def __init__(self):
        super().__init__()
        self.updates = 0
        self.rows("transactions").append({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "payment_status": "completed", "transaction_id": "pi_1"})

    async def update(self, model, where=None, data=None, **options):
        payload = {"where": where or {}, "data": data, **options}
        self.updates += 1
        return await super().update(model, where, data, **options)


class _Provider(PaymentProvider):
    TYPE_NAME = "fake"

    async def initiate_payment(self, params): ...
    async def verify_payment(self, params): ...
    async def refund_payment(self, params): ...
    async def handle_webhook(self, params): ...


def _provider(engine):
    return _Provider({}, FakePayments(engine))


def _row(engine):
    return engine.rows("transactions")[0]


class TestRecordRefund:
    async def test_first_refund_marks_refunded_and_records_it(self):
        engine = CountingCrud()
        assert await _provider(engine)._record_refund("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "re_1", 500, {"note": "x"}) is True

        row = _row(engine)
        assert row["payment_status"] == "refunded"
        assert row["refunded_on"] is not None
        assert row["ipn_dump"] == {"note": "x"}
        [entry] = row["refunded_meta"]["refunds"]
        assert entry["id"] == "re_1"
        assert entry["amount"] == 500
        [refund] = engine.rows("refunds")
        assert (refund["refund_id"], refund["transaction_id"], refund["status"]) == ("re_1", "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "succeeded")

    async def test_repeat_of_the_same_refund_is_skipped_and_writes_nothing(self):
        engine = CountingCrud()
        provider = _provider(engine)
        await provider._record_refund("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "re_1", 500, {})
        writes = engine.updates

        assert await provider._record_refund("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "re_1", 500, {}) is False
        assert engine.updates == writes
        assert len(engine.rows("refunds")) == 1

    async def test_a_second_partial_refund_is_recorded_alongside_the_first(self):
        engine = CountingCrud()
        provider = _provider(engine)
        assert await provider._record_refund("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "re_1", 300, {}) is True
        assert await provider._record_refund("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "re_2", 200, {}) is True

        ids = [r["id"] for r in _row(engine)["refunded_meta"]["refunds"]]
        assert ids == ["re_1", "re_2"]

    async def test_a_missing_refund_id_is_always_recorded(self):
        engine = CountingCrud()
        provider = _provider(engine)
        assert await provider._record_refund("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", None, 100, {}) is True
        assert await provider._record_refund("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", None, 100, {}) is True
        assert len(_row(engine)["refunded_meta"]["refunds"]) == 2

    async def test_the_transaction_id_is_left_alone(self):
        engine = CountingCrud()
        await _provider(engine)._record_refund("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "re_1", 500, {})
        assert _row(engine)["transaction_id"] == "pi_1"

    async def test_unknown_transaction_raises(self):
        with pytest.raises(KirakException) as ei:
            await _provider(CountingCrud())._record_refund("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0194", "re_1", 500, {})
        assert ei.value.code == "TRANSACTION_NOT_FOUND"


class TestConcurrentRefunds:
    async def test_refunds_delivered_together_are_all_recorded(self):
        """Three refund.processed deliveries at once left only two recorded when
        each read the JSON list, appended and wrote it back."""
        engine = CountingCrud()
        _row(engine).update({"amount": 66667, "quantity": 1})
        provider = _provider(engine)

        results = await asyncio.gather(*(
            provider._record_refund_total(_row(engine), refund_id, amount, {})
            for refund_id, amount in (("r1", 33333), ("r2", 33333), ("r3", 1))
        ))

        assert [recorded for recorded, _ in results] == [True, True, True]
        assert sorted(r["refund_id"] for r in engine.rows("refunds")) == ["r1", "r2", "r3"]
        assert len(_row(engine)["refunded_meta"]["refunds"]) == 3
        assert _row(engine)["payment_status"] == "refunded"

    async def test_the_same_refund_delivered_twice_at_once_is_recorded_once(self):
        engine = CountingCrud()
        provider = _provider(engine)

        results = await asyncio.gather(*(provider._record_refund("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "r1", 100, {}) for _ in range(2)))

        assert sorted(results) == [False, True]
        assert len(engine.rows("refunds")) == 1

    async def test_a_partial_refund_never_moves_a_refunded_row_back(self):
        engine = CountingCrud()
        _row(engine).update({"amount": 1000, "quantity": 1, "payment_status": "refunded"})

        await _provider(engine)._record_refund("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "late", 100, {})

        assert _row(engine)["payment_status"] == "refunded"

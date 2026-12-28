"""Tests for Stripe refund handling: transaction_id storage and
per-refund dedup."""

from tests.test_payments.conftest import FakePayments, fake_stripe, with_refunds_table

REFUND_LIST = ("GET", "refunds")


class _Engine:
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


FakeEngine = with_refunds_table(_Engine)


def _provider(engine):
    from kirak.payments.services.stripe import StripeProvider
    provider = StripeProvider(config={"secret_key": "sk_test_fake_key"})
    provider.payments = FakePayments(engine)
    return provider


class TestCheckoutCompletionStoresPaymentIntent:
    async def test_transaction_id_becomes_the_payment_intent(self):
        engine = FakeEngine()
        provider = _provider(engine)
        engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"] = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "payment_status": "pending", "transaction_id": "cs_test_1"}

        await provider._update_transaction_complete("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", {
            "payment_status": "completed",
            "stripe_transaction_id": "pi_real_123",
            "ipn_dump": {},
        }, once=True)

        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["transaction_id"] == "pi_real_123"

    async def test_no_stripe_transaction_id_leaves_the_column_untouched(self):
        engine = FakeEngine()
        provider = _provider(engine)
        engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"] = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "payment_status": "pending", "transaction_id": "cs_test_1"}

        await provider._update_transaction_complete("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", {
            "payment_status": "processing",
            "ipn_dump": {},
        })

        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["transaction_id"] == "cs_test_1"


def _charge_refunded_event(refund_id="re_1", pi_id="pi_real_123", amount=1000, amount_refunded=1000, charge_amount=None):
    event = {
        "payment_intent": pi_id,
        "id": "ch_1",
        "amount_refunded": amount_refunded,
        "refunds": {"data": [{"id": refund_id, "amount": amount}]},
    }
    if charge_amount is not None:
        event["amount"] = charge_amount
    return event


def _engine_with_payment():
    engine = FakeEngine()
    engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"] = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "payment_status": "completed", "transaction_id": "pi_real_123"}
    return engine


class TestChargeRefundedDedup:
    async def test_first_delivery_marks_refunded_and_records_the_refund(self):
        engine = _engine_with_payment()

        result = await _provider(engine)._on_charge_refunded(_charge_refunded_event())

        assert result["success"] is True
        assert "already_processed" not in result
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "refunded"
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["refunded_on"] is not None
        [entry] = engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["refunded_meta"]["refunds"]
        assert (entry["id"], entry["amount"]) == ("re_1", 1000)

    async def test_repeat_delivery_of_the_same_refund_is_skipped(self):
        engine = _engine_with_payment()
        provider = _provider(engine)

        await provider._on_charge_refunded(_charge_refunded_event())
        engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] = "REFUNDED_THEN_CHANGED"  # sentinel: must not be touched again
        result = await provider._on_charge_refunded(_charge_refunded_event())

        assert result["success"] is True
        assert result["already_processed"] is True
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "REFUNDED_THEN_CHANGED"
        assert len(engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["refunded_meta"]["refunds"]) == 1

    async def test_a_second_partial_refund_on_the_same_charge_is_not_a_repeat(self):
        """Two distinct refund ids on one charge (partial refunds) must both run."""
        engine = _engine_with_payment()
        provider = _provider(engine)

        first = await provider._on_charge_refunded(_charge_refunded_event(refund_id="re_1", amount=300, amount_refunded=300))
        second = await provider._on_charge_refunded(_charge_refunded_event(refund_id="re_2", amount=200, amount_refunded=500))

        assert "already_processed" not in first
        assert "already_processed" not in second
        assert [r["id"] for r in engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["refunded_meta"]["refunds"]] == ["re_1", "re_2"]

    async def test_the_payment_intent_stays_on_the_row_so_later_refunds_find_it(self):
        engine = _engine_with_payment()
        provider = _provider(engine)

        await provider._on_charge_refunded(_charge_refunded_event(refund_id="re_1"))
        result = await provider._on_charge_refunded(_charge_refunded_event(refund_id="re_2"))

        assert result["success"] is True
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["transaction_id"] == "pi_real_123"


class TestRefundStatusFidelity:
    """A refund that covers less than the full charge must not be reported as REFUNDED --
    amount_refunded is cumulative across every refund of the charge, so comparing it to
    the charge's own amount correctly handles several partial refunds adding up."""

    async def test_full_refund_sets_refunded(self):
        engine = _engine_with_payment()
        result = await _provider(engine)._on_charge_refunded(
            _charge_refunded_event(charge_amount=2999, amount_refunded=2999)
        )
        assert result["success"] is True
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "refunded"

    async def test_partial_refund_sets_partially_refunded(self):
        engine = _engine_with_payment()
        result = await _provider(engine)._on_charge_refunded(
            _charge_refunded_event(charge_amount=2999, amount_refunded=1000)
        )
        assert result["success"] is True
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "partially_refunded"

    async def test_a_second_partial_refund_that_completes_the_charge_sets_refunded(self):
        engine = _engine_with_payment()
        provider = _provider(engine)
        await provider._on_charge_refunded(
            _charge_refunded_event(refund_id="re_1", charge_amount=2999, amount_refunded=1000)
        )
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "partially_refunded"
        await provider._on_charge_refunded(
            _charge_refunded_event(refund_id="re_2", charge_amount=2999, amount_refunded=2999)
        )
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "refunded"


class TestRefundsListedFromStripe:
    """Since API 2022-11-15 a Charge carries no refunds; reading the first entry fell
    back to the charge id, so every later refund of the charge looked like a repeat."""

    async def test_every_refund_of_the_charge_is_recorded(self):
        engine = _engine_with_payment()
        provider = _provider(engine)
        charge = {"id": "ch_1", "payment_intent": "pi_real_123", "amount": 2999, "amount_refunded": 999}
        first_list = {"data": [{"id": "re_1", "amount": 999, "status": "succeeded"}]}
        second_list = {"data": [
            {"id": "re_2", "amount": 2000, "status": "succeeded"}, {"id": "re_1", "amount": 999, "status": "succeeded"},
        ]}

        fake_stripe(provider, {REFUND_LIST: [first_list, second_list]})
        first = await provider._on_charge_refunded(charge)
        second = await provider._on_charge_refunded({**charge, "amount_refunded": 2999})

        assert (first["refund_id"], second["refund_id"]) == ("re_1", "re_2")
        assert [r["id"] for r in engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["refunded_meta"]["refunds"]] == ["re_1", "re_2"]
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "refunded"

    async def test_a_delivery_records_only_the_refunds_its_snapshot_covers(self):
        """Two refunds made quickly: the list read for the first delivery already holds
        both. Recording both then left the row PARTIALLY_REFUNDED (the first snapshot's
        status) and the second delivery a repeat, with no event for the second refund."""
        engine = _engine_with_payment()
        provider = _provider(engine)
        charge = {"id": "ch_1", "payment_intent": "pi_real_123", "amount": 2999, "amount_refunded": 999}
        both = {"data": [
            {"id": "re_2", "amount": 2000, "status": "succeeded"}, {"id": "re_1", "amount": 999, "status": "succeeded"},
        ]}

        fake_stripe(provider, {REFUND_LIST: both})
        first = await provider._on_charge_refunded(charge)
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "partially_refunded"
        second = await provider._on_charge_refunded({**charge, "amount_refunded": 2999})

        assert (first["refund_id"], second["refund_id"]) == ("re_1", "re_2")
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "refunded"

    async def test_a_missed_delivery_is_caught_up_by_the_next(self):
        engine = _engine_with_payment()
        charge = {"id": "ch_1", "payment_intent": "pi_real_123", "amount": 2999, "amount_refunded": 2999}
        both = {"data": [
            {"id": "re_2", "amount": 2000, "status": "succeeded"}, {"id": "re_1", "amount": 999, "status": "succeeded"},
        ]}
        provider = _provider(engine)
        fake_stripe(provider, {REFUND_LIST: both})
        await provider._on_charge_refunded(charge)
        assert [r["id"] for r in engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["refunded_meta"]["refunds"]] == ["re_1", "re_2"]
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "refunded"

    async def test_a_failed_refund_is_not_recorded(self):
        engine = _engine_with_payment()
        charge = {"id": "ch_1", "payment_intent": "pi_real_123", "amount": 2999, "amount_refunded": 0}
        provider = _provider(engine)
        fake_stripe(provider, {REFUND_LIST: {"data": [{"id": "re_x", "amount": 999, "status": "failed"}]}})
        result = await provider._on_charge_refunded(charge)
        assert result["already_processed"] is True

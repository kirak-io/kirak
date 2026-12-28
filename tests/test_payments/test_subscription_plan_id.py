"""subscriptions.plan_id is written by all three providers on create and update."""
from unittest.mock import patch

import pytest
from tests.test_payments.conftest import FakePayments, fake_stripe

EXPIRY = 1_900_000_000


class FakeEngine:
    """One subscriptions table and one transactions table, upsert-by-subscription_id."""

    def __init__(self, transactions=None, subscriptions=None):
        self.transactions = {t["id"]: dict(t) for t in (transactions or [])}
        self.subscriptions = {s["subscription_id"]: dict(s) for s in (subscriptions or [])}
        self.next_id = 100

    async def fetch(self, model, where=None, **options):
        params = {**(where or {}), **options}
        if model == "subscriptions":
            return {"data": [s for s in self.subscriptions.values()
                              if s["subscription_id"] == params.get("subscription_id")]}
        if "id" in params:
            return {"data": [t for t in self.transactions.values() if t["id"] == params["id"]]}
        if "subscription_id" in params:
            return {"data": [t for t in self.transactions.values()
                              if t.get("subscription_id") == params.get("subscription_id")]}
        return {"data": [t for t in self.transactions.values()
                          if t.get("transaction_id") == params.get("transaction_id")]}

    async def create(self, model, data, **options):
        payload = {"data": data, **options}
        self.next_id += 1
        row = {"id": self.next_id, **payload["data"]}
        if model == "subscriptions":
            self.subscriptions[row["subscription_id"]] = row
        else:
            self.transactions[self.next_id] = row
        return {"data": {"id": self.next_id}}

    async def update(self, model, where=None, data=None, **options):
        payload = {"where": where or {}, "data": data, **options}
        where, data = payload["where"], payload["data"]
        if model == "subscriptions":
            self.subscriptions[where["subscription_id"]].update(data)
        else:
            self.transactions[where["id"]].update(data)
        return {"data": {"updated_count": 1}}


# ---------------------------------------------------------------- Stripe
SUBSCRIPTION = ("GET", "subscriptions/sub_1")


def _stripe(engine):
    """Activation reads sub_1 for the period end and the plan, so that call is answered here."""
    from kirak.payments.services.stripe import StripeProvider
    provider = StripeProvider(config={"secret_key": "sk_test_x"}, payments=FakePayments(engine))
    fake_stripe(provider, {SUBSCRIPTION: {
        "current_period_end": EXPIRY,
        "items": {"data": [{"plan": {"interval_count": 1, "id": "price_pro"}}]},
    }})
    return provider


STRIPE_SESSION = {
    "id": "cs_1", "mode": "subscription", "amount_total": 500,
    "metadata": {"user_id": "7", "subscription_plan_id": "price_pro"},
}


class TestStripeActivateSubscriptionWritesPlanId:
    async def test_plan_id_is_stored_on_activation(self):
        engine = FakeEngine()
        await _stripe(engine)._activate_subscription(dict(STRIPE_SESSION), "sub_1", "a@b.co", 1)
        assert engine.subscriptions["sub_1"]["plan_id"] == "price_pro"

    async def test_a_repeat_activation_keeps_the_plan_id_current(self):
        engine = FakeEngine(subscriptions=[{
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "subscription_id": "sub_1", "user_id": 7, "status": "active",
            "plan_id": "price_old", "expires_on": None,
        }])
        session = dict(STRIPE_SESSION, metadata={"user_id": "7", "subscription_plan_id": "price_new"})
        await _stripe(engine)._activate_subscription(session, "sub_1", "a@b.co", 1)
        assert engine.subscriptions["sub_1"]["plan_id"] == "price_new"

    async def test_quantity_is_stored_on_activation(self):
        """Regression: _activate_subscription received quantity but never wrote it, so
        every Stripe subscription's quantity column silently stayed at its schema default
        of 1 regardless of what the customer actually bought and was correctly charged for
        (the checkout session's own line item quantity is unaffected -- this is a stored-
        data bug, not a billing one)."""
        engine = FakeEngine()
        await _stripe(engine)._activate_subscription(dict(STRIPE_SESSION), "sub_1", "a@b.co", 5)
        assert engine.subscriptions["sub_1"]["quantity"] == 5


class TestStripeSubscriptionUpdatedWritesPlanId:
    async def test_a_plan_change_updates_plan_id(self):
        engine = FakeEngine(subscriptions=[{
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "subscription_id": "sub_1", "user_id": 7, "status": "active",
            "plan_id": "price_old", "expires_on": None,
        }])
        subscription = {
            "id": "sub_1", "status": "active",
            "items": {"data": [{"plan": {"interval_count": 1, "id": "price_new"}}]},
            "current_period_end": EXPIRY,
        }
        await _stripe(engine)._on_subscription_updated(subscription)
        assert engine.subscriptions["sub_1"]["plan_id"] == "price_new"


# ---------------------------------------------------------------- Razorpay
def _razorpay(engine):
    pytest.importorskip("razorpay")
    from kirak.payments.services.razorpay import RazorpayProvider
    return RazorpayProvider(
        config={"key_id": "rzp_test_x", "key_secret": "s"}, payments=FakePayments(engine),
    )


class TestRazorpaySubscriptionActivatedWritesPlanId:
    async def test_plan_id_is_stored_on_activation(self):
        engine = FakeEngine(transactions=[
            {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 7, "payment_status": "pending", "transaction_id": "sub_1"},
        ])
        subscription = {"id": "sub_1", "status": "active", "plan_id": "plan_pro", "current_end": EXPIRY}
        await _razorpay(engine)._on_subscription_activated(subscription)
        assert engine.subscriptions["sub_1"]["plan_id"] == "plan_pro"

    async def test_no_transaction_found_is_a_no_op(self):
        engine = FakeEngine()
        result = await _razorpay(engine)._on_subscription_activated(
            {"id": "sub_missing", "status": "active", "plan_id": "plan_pro"}
        )
        assert result["success"] is True
        assert engine.subscriptions == {}


class TestRazorpaySubscriptionUpdatedWritesPlanId:
    async def test_a_plan_change_updates_plan_id(self):
        engine = FakeEngine(subscriptions=[{
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "subscription_id": "sub_1", "user_id": 7, "status": "active",
            "plan_id": "plan_old", "expires_on": None,
        }])
        subscription = {"id": "sub_1", "status": "active", "plan_id": "plan_new", "current_end": EXPIRY}
        await _razorpay(engine)._on_subscription_updated(subscription)
        assert engine.subscriptions["sub_1"]["plan_id"] == "plan_new"

    async def test_missing_plan_id_on_the_payload_leaves_the_stored_one_alone(self):
        """Razorpay's entity always includes plan_id, but don't let a stray event blank it."""
        engine = FakeEngine(subscriptions=[{
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "subscription_id": "sub_1", "user_id": 7, "status": "active",
            "plan_id": "plan_old", "expires_on": None,
        }])
        await _razorpay(engine)._on_subscription_updated({"id": "sub_1", "status": "active"})
        assert engine.subscriptions["sub_1"]["plan_id"] == "plan_old"


# ---------------------------------------------------------------- Square
def _square(engine):
    pytest.importorskip("square")
    with patch("kirak.payments.services.square.Square"):
        from kirak.payments.services.square import SquareProvider
        return SquareProvider(
            config={"access_token": "t", "location_id": "L1"}, payments=FakePayments(engine),
        )


def _square_engine_with_pending_transaction():
    return FakeEngine(transactions=[{
        "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 7, "payment_email": "a@b.co",
        "payment_status": "pending", "transaction_id": "order_1",
    }])


class TestSquareSubscriptionCreatedWritesASubscriptionRow:
    async def test_a_subscriptions_row_is_created(self):
        engine = _square_engine_with_pending_transaction()
        subscription = {"id": "sub_1", "order_id": "order_1", "plan_id": "sqplan_pro", "status": "active"}
        result = await _square(engine)._on_subscription_created(subscription)
        assert result["success"] is True
        assert engine.subscriptions["sub_1"]["user_id"] == 7
        assert engine.subscriptions["sub_1"]["plan_id"] == "sqplan_pro"
        assert engine.subscriptions["sub_1"]["payment_service"] == "square"

    async def test_no_order_id_is_a_no_op_as_before(self):
        engine = _square_engine_with_pending_transaction()
        result = await _square(engine)._on_subscription_created({"id": "sub_1", "plan_id": "sqplan_pro"})
        assert result["success"] is True
        assert engine.subscriptions == {}

    async def test_no_matching_transaction_is_a_no_op_as_before(self):
        engine = FakeEngine()
        result = await _square(engine)._on_subscription_created(
            {"id": "sub_1", "order_id": "order_missing", "plan_id": "sqplan_pro"}
        )
        assert result["success"] is True
        assert engine.subscriptions == {}

    async def test_the_transaction_stays_pending_and_gets_the_subscription_id(self):
        engine = _square_engine_with_pending_transaction()
        subscription = {"id": "sub_1", "order_id": "order_1", "plan_id": "sqplan_pro", "status": "active",
                         "customer_id": "cust_1"}
        await _square(engine)._on_subscription_created(subscription)
        assert engine.transactions["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "pending"
        assert engine.transactions["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["subscription_id"] == "sub_1"


class TestSquareSubscriptionUpdatedWritesTheSubscriptionRow:
    async def test_a_plan_change_updates_the_subscriptions_row(self):
        engine = FakeEngine(
            transactions=[{"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 7, "payment_status": "active",
                           "transaction_id": "order_1", "subscription_id": "sub_1"}],
            subscriptions=[{"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "subscription_id": "sub_1", "user_id": 7, "status": "active",
                             "plan_id": "sqplan_old", "payment_service": "square"}],
        )
        subscription = {"id": "sub_1", "status": "active", "plan_id": "sqplan_new"}
        await _square(engine)._on_subscription_updated(subscription)
        assert engine.subscriptions["sub_1"]["plan_id"] == "sqplan_new"

    async def test_no_matching_subscriptions_row_is_a_no_op(self):
        """A subscription created before this fix shipped has no row yet -- update must
        not crash, just skip (the next full re-sync or a future event creates it)."""
        engine = FakeEngine(transactions=[{"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 7, "payment_status": "active",
                                           "transaction_id": "order_1", "subscription_id": "sub_1"}])
        result = await _square(engine)._on_subscription_updated({"id": "sub_1", "status": "active"})
        assert result["success"] is True
        assert engine.subscriptions == {}

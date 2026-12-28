# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A completed payment reported twice runs the completed hook once.

Webhooks are delivered at least once. The provider marks the transaction
COMPLETED with one conditional UPDATE (PaymentProvider.claim_completion); a
repeat finds the row already COMPLETED or REFUNDED, reports
``already_processed`` and Payments.handle_webhook skips the event's hook.
"""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from kirak.core.exceptions import KirakException
from kirak.core.manifest import PaymentsManifest
from kirak.payments.payments import Payments
from kirak.payments.providers.base import PaymentProvider
from tests.test_payments.conftest import FakePayments


class FakeEngine:
    """Just enough of the CRUD engine: one transactions table with the conditional
    UPDATE semantics (`id`, `payment_status__not_in`) and an updated_count."""

    def __init__(self, rows):
        self.rows = {row["id"]: dict(row) for row in rows}
        self.fail_updates = False

    async def update(self, model, where=None, data=None, **options):
        payload = {"where": where or {}, "data": data, **options}
        if self.fail_updates:
            raise RuntimeError("database is down")
        where, data = payload["where"], payload["data"]
        row = self.rows.get(where["id"])
        blocked = where.get("payment_status__not_in", ())
        if row is None or row["payment_status"] in blocked:
            return {"data": {"updated_count": 0}}
        row.update(data)
        return {"data": {"updated_count": 1}}

    async def fetch(self, model, where=None, **options):
        params = {**(where or {}), **options}
        if "id" in params:
            rows = [r for r in self.rows.values() if r["id"] == params["id"]]
        else:
            rows = [r for r in self.rows.values() if r.get("transaction_id") == params.get("transaction_id")]
        return {"data": rows}

    async def create(self, model, data, **options):
        payload = {"data": data, **options}
        return {"data": {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0063"}}


def _engine(status="pending", **extra):
    return FakeEngine([{"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "payment_status": status, "transaction_id": "order_1", **extra}])


class _Provider(PaymentProvider):
    TYPE_NAME = "fake"

    async def initiate_payment(self, params): ...
    async def verify_payment(self, params): ...
    async def refund_payment(self, params): ...
    async def handle_webhook(self, params): ...


# ---------------------------------------------------------------- the base helper
class TestClaimCompletion:
    async def test_first_claim_wins_and_second_is_a_repeat(self):
        engine = _engine()
        provider = _Provider({}, FakePayments(engine))
        assert await provider.claim_completion("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", {"payment_status": "completed"}) is True
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "completed"
        assert await provider.claim_completion("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", {"payment_status": "completed"}) is False

    async def test_a_refunded_payment_is_not_claimed_again(self):
        provider = _Provider({}, FakePayments(_engine("refunded")))
        assert await provider.claim_completion("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", {"payment_status": "completed"}) is False

    async def test_a_partially_refunded_payment_is_not_claimed_again(self):
        """A partial refund proves the charge already completed -- a delayed/duplicate
        completion event must not clobber that state back toward COMPLETED."""
        provider = _Provider({}, FakePayments(_engine("partially_refunded")))
        assert await provider.claim_completion("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", {"payment_status": "completed"}) is False

    @pytest.mark.parametrize("status", ["pending", "processing", "failed", "cancelled"])
    async def test_unsettled_rows_can_be_claimed(self, status):
        provider = _Provider({}, FakePayments(_engine(status)))
        assert await provider.claim_completion("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", {"payment_status": "completed"}) is True

    async def test_a_repeat_does_not_rewrite_the_row(self):
        engine = _engine("completed", ipn_dump={"first": True})
        provider = _Provider({}, FakePayments(engine))
        await provider.claim_completion("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", {"payment_status": "completed", "ipn_dump": {"first": False}})
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["ipn_dump"] == {"first": True}

    async def test_missing_transaction_raises_instead_of_looking_like_a_repeat(self):
        provider = _Provider({}, FakePayments(_engine()))
        with pytest.raises(KirakException) as ei:
            await provider.claim_completion("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0194", {"payment_status": "completed"})
        assert ei.value.code == "TRANSACTION_NOT_FOUND"

    async def test_database_error_propagates(self):
        engine = _engine()
        engine.fail_updates = True
        provider = _Provider({}, FakePayments(engine))
        with pytest.raises(RuntimeError):
            await provider.claim_completion("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", {"payment_status": "completed"})


# ---------------------------------------------------------------- webhook event dedup
class WebhookEventsEngine:
    """Just enough of the CRUD engine for the payments_webhook_events table."""

    def __init__(self, existing_keys=None):
        self.existing = set(existing_keys or [])
        self.created = []

    async def fetch(self, model, where=None, **options):
        params = {**(where or {}), **options}
        key = params.get("event_key")
        return {"data": [{"event_key": key}] if key in self.existing else []}

    async def create(self, model, data, **options):
        payload = {"data": data, **options}
        key = payload["data"]["event_key"]
        self.created.append(payload["data"])
        self.existing.add(key)
        return {"data": {"id": len(self.created)}}


class TestEventDedup:
    async def test_unseen_event_is_not_already_processed(self):
        provider = _Provider({}, FakePayments(WebhookEventsEngine()))
        assert await provider._kirak_event_already_processed("stripe", "evt_1") is False

    async def test_seen_event_is_already_processed(self):
        provider = _Provider({}, FakePayments(WebhookEventsEngine(existing_keys={"stripe:evt_1"})))
        assert await provider._kirak_event_already_processed("stripe", "evt_1") is True

    async def test_mark_processed_then_seen(self):
        provider = _Provider({}, FakePayments(WebhookEventsEngine()))
        await provider._kirak_mark_event_processed("stripe", "evt_1", "checkout.session.completed")
        assert await provider._kirak_event_already_processed("stripe", "evt_1") is True

    async def test_empty_event_id_is_never_already_processed(self):
        provider = _Provider({}, FakePayments(WebhookEventsEngine()))
        assert await provider._kirak_event_already_processed("stripe", "") is False

    async def test_marking_an_empty_event_id_is_a_no_op(self):
        engine = WebhookEventsEngine()
        provider = _Provider({}, FakePayments(engine))
        await provider._kirak_mark_event_processed("stripe", "", "some.event")
        assert engine.created == []

    async def test_different_services_do_not_collide_on_the_same_event_id(self):
        provider = _Provider({}, FakePayments(WebhookEventsEngine(existing_keys={"stripe:evt_1"})))
        assert await provider._kirak_event_already_processed("razorpay", "evt_1") is False


def test_conditional_update_becomes_a_not_in_clause():
    """The claim relies on `payment_status__not_in` reaching SQL as NOT IN (...)."""
    from kirak.core.utils.query_builder import build_condition, parse_field_operator
    field, operator = parse_field_operator("payment_status__not_in")
    assert (field, operator) == ("payment_status", "NOT IN")
    sql, params, _ = build_condition(field, operator, ["completed", "refunded"], None, 0)
    assert "NOT IN" in sql
    assert list(params) == ["completed", "refunded"]


# ---------------------------------------------------------------- Payments.handle_webhook
class _EchoProvider(_Provider):
    TYPE_NAME = "echo"
    EVENT_MAP = {"paid": "after_payment_completed"}

    async def handle_webhook(self, params):
        data = {"event_type": "paid"}
        if params.get("signature") == "repeat":
            data["already_processed"] = True
        return {"status": "success", "data": data}


def _module():
    manifest = PaymentsManifest(default_provider="echo", providers={"echo": {"type": "echo"}})
    module = Payments(kirak=MagicMock(), kirak_instance=SimpleNamespace(manifest=SimpleNamespace(payments=manifest)))
    module.register_provider("echo", _EchoProvider)
    events = []

    async def record(payload):
        events.append(payload["data"]["event"])
        return payload

    module.hooks["payments"] = {"after_webhook": [record]}
    return module, events


class TestPaymentsReportsNoEventForARepeat:
    async def test_first_delivery_reports_the_event(self):
        module, events = _module()
        await module.handle_webhook({"service": "echo", "payload": b"{}", "signature": "s"})
        assert events == ["payment_completed"]

    async def test_repeat_reports_no_event_but_still_fires_after_webhook(self):
        module, events = _module()
        await module.handle_webhook({"service": "echo", "payload": b"{}", "signature": "repeat"})
        assert events == [None]


# ---------------------------------------------------------------- Stripe
def _stripe(engine):
    from kirak.payments.services.stripe import StripeProvider
    return StripeProvider(config={"secret_key": "sk_test_x"}, payments=FakePayments(engine))


def _session(payment_status="paid"):
    return {"id": "cs_1", "mode": "payment", "payment_status": payment_status, "payment_intent": "pi_1",
            "metadata": {"db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}, "customer_details": {"email": "a@b.co"}}


def _checkout_engine(status="pending"):
    """The row a Stripe checkout made: it holds the session's id (in ipn_dump too, once
    completed)."""
    return _engine(status, transaction_id="cs_1", ipn_dump={"session_id": "cs_1"})


class TestStripeCheckoutRedelivery:
    async def test_second_delivery_is_marked_already_processed(self):
        provider = _stripe(_checkout_engine())
        first = await provider._on_checkout_completed(_session())
        second = await provider._on_checkout_completed(_session())
        assert first["success"] is True and "already_processed" not in first
        assert second["success"] is True and second["already_processed"] is True

    async def test_unpaid_session_is_never_claimed(self):
        engine = _checkout_engine()
        provider = _stripe(engine)
        result = await provider._on_checkout_completed(_session("unpaid"))
        assert "already_processed" not in result
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "pending"

    async def test_database_failure_is_an_error_not_a_repeat(self):
        engine = _checkout_engine()
        engine.fail_updates = True
        result = await _stripe(engine)._on_checkout_completed(_session())
        assert result["success"] is False

    async def test_a_session_of_another_database_on_the_account_is_not_ours(self):
        """Another Kirak database on the same Stripe account names its own row 1."""
        engine = _checkout_engine()
        other = {**_session(), "id": "cs_other_db"}
        result = await _stripe(engine)._on_checkout_completed(other)
        assert result["already_processed"] is True
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "pending"

    async def test_subscription_is_still_activated_on_a_repeat(self):
        provider = _stripe(_checkout_engine("completed"))
        session = {**_session(), "mode": "subscription", "subscription": "sub_1", "invoice": "in_1"}
        with patch.object(provider, "_activate_subscription") as activate:
            result = await provider._on_checkout_completed(session)
        assert result["already_processed"] is True
        activate.assert_awaited_once()

    async def test_one_time_payment_reports_user_id_and_customer_id(self):
        """Regression: a hook reacting to a one-time payment needs user_id and
        the Stripe customer id to update its own app's user/billing records -- neither was
        ever surfaced for the one-time (non-subscription) path."""
        provider = _stripe(_checkout_engine())
        session = {**_session(), "metadata": {"db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": "42"}, "customer": "cus_123"}
        result = await provider._on_checkout_completed(session)
        assert result["user_id"] == "42"
        assert result["customer_id"] == "cus_123"

    async def test_subscription_reports_the_plan_id(self):
        """Regression: subscription_plan_id (the Stripe Price ID) is stored in
        session metadata at checkout-session creation but was never surfaced in the webhook
        result, so a hook could not tell which plan a subscriber just activated."""
        provider = _stripe(_checkout_engine())
        session = {
            **_session(), "mode": "subscription", "subscription": "sub_1", "invoice": "in_1",
            "metadata": {"db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": "42", "subscription_plan_id": "price_pro_monthly"},
        }
        with patch.object(provider, "_activate_subscription"):
            result = await provider._on_checkout_completed(session)
        assert result["subscription_plan_id"] == "price_pro_monthly"


class TestStripeConnectCheckoutRedelivery:
    async def test_second_delivery_is_marked_already_processed(self):
        from kirak.payments.services.stripe_connect import StripeConnectProvider
        provider = StripeConnectProvider(config={"secret_key": "sk_test_x"}, payments=FakePayments(_checkout_engine()))
        session = {**_session(), "metadata": {"db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "stripe_account_id": "acct_1"}}
        first = await provider._on_connect_checkout_completed(session)
        second = await provider._on_connect_checkout_completed(session)
        assert "already_processed" not in first
        assert second["already_processed"] is True


# ---------------------------------------------------------------- Razorpay
class TestRazorpayCaptureRedelivery:
    async def test_second_capture_is_marked_already_processed(self):
        pytest.importorskip("razorpay")
        from kirak.payments.services.razorpay import RazorpayProvider
        provider = RazorpayProvider(config={"key_id": "k", "key_secret": "s"}, payments=FakePayments(_engine()))
        payment = {"id": "pay_1", "notes": {"db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}, "email": "a@b.co"}
        first = await provider._on_payment_captured(payment)
        second = await provider._on_payment_captured(payment)
        assert "already_processed" not in first
        assert second["already_processed"] is True


# ---------------------------------------------------------------- Square
def _square(engine):
    pytest.importorskip("square")
    with patch("kirak.payments.services.square.Square"):
        from kirak.payments.services.square import SquareProvider
        return SquareProvider(
            config={"access_token": "t", "location_id": "L1"},
            payments=FakePayments(engine),
        )


def _pay(status, **extra):
    return {"id": "p1", "order_id": "order_1", "status": status, **extra}


class TestSquareRedelivery:
    async def test_completed_payment_reported_twice(self):
        provider = _square(_engine())
        first = await provider._on_payment_updated(_pay("COMPLETED"))
        second = await provider._on_payment_updated(_pay("COMPLETED"))
        assert "already_processed" not in first
        assert second["already_processed"] is True

    async def test_created_already_complete_then_updated(self):
        provider = _square(_engine())
        first = await provider._on_payment_created(_pay("COMPLETED"))
        second = await provider._on_payment_updated(_pay("COMPLETED"))
        assert "already_processed" not in first
        assert second["already_processed"] is True

    async def test_approved_then_completed_fires_once(self):
        engine = _engine()
        provider = _square(engine)
        await provider._on_payment_created(_pay("APPROVED"))
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "processing"
        completed = await provider._on_payment_updated(_pay("COMPLETED"))
        assert "already_processed" not in completed


class TestSquareOutOfOrderEvents:
    async def test_order_completed_arriving_first_does_not_swallow_the_payment_hook(self):
        engine = _engine()
        provider = _square(engine)
        await provider._on_order_updated({"id": "order_1", "state": "completed"})
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "pending"
        result = await provider._on_payment_updated(_pay("COMPLETED"))
        assert "already_processed" not in result

    async def test_late_payment_created_does_not_regress_a_completed_payment(self):
        engine = _engine("completed")
        await _square(engine)._on_payment_created(_pay("APPROVED"))
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "completed"

    @pytest.mark.parametrize("state", ["OPEN", "canceled"])
    async def test_late_order_update_does_not_regress_a_completed_payment(self, state):
        engine = _engine("completed")
        await _square(engine)._on_order_updated({"id": "order_1", "state": state})
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "completed"

    async def test_payment_update_after_a_refund_does_not_reopen_it(self):
        engine = _engine("refunded")
        result = await _square(engine)._on_payment_updated(_pay("COMPLETED"))
        assert result["already_processed"] is True
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "refunded"

    async def test_failed_then_completed_still_fires(self):
        engine = _engine()
        provider = _square(engine)
        await provider._on_payment_updated(_pay("FAILED"))
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "failed"
        result = await provider._on_payment_updated(_pay("COMPLETED"))
        assert "already_processed" not in result

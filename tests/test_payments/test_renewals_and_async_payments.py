# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Renewal webhooks skip their hook on a repeat, and unpaid Stripe sessions do not
run the completed hook.

Renewals (Stripe invoice.payment_succeeded, Razorpay subscription.charged): the
transaction row marks a renewal as done, so it is saved after the subscription
has been extended. A repeat reports ``already_processed``.

Checkout sessions paid by a delayed method (bank debits) arrive as
checkout.session.completed with payment_status "unpaid"; the money is reported
later by async_payment_succeeded or async_payment_failed.
"""
from unittest.mock import patch

import pytest
from tests.test_payments.conftest import FakePayments, fake_stripe

EXPIRY = 1_900_000_000


class FakeEngine:
    """transactions and subscriptions tables with the conditional-update semantics."""

    def __init__(self, transactions=None, subscriptions=None):
        self.transactions = {t["id"]: dict(t) for t in (transactions or [])}
        self.subscriptions = {s["subscription_id"]: dict(s) for s in (subscriptions or [])}
        self.fail_create = False
        self.next_id = 100

    async def fetch(self, model, where=None, **options):
        params = {**(where or {}), **options}
        if model == "subscriptions":
            return {"data": [s for s in self.subscriptions.values() if s["subscription_id"] == params.get("subscription_id")]}
        if "id" in params:
            return {"data": [t for t in self.transactions.values() if t["id"] == params["id"]]}
        return {"data": [t for t in self.transactions.values() if t.get("transaction_id") == params.get("transaction_id")]}

    async def create(self, model, data, **options):
        payload = {"data": data, **options}
        if self.fail_create:
            raise RuntimeError("database is down")
        self.next_id += 1
        self.transactions[self.next_id] = {"id": self.next_id, "payment_status": "completed", **payload["data"]}
        return {"data": {"id": self.next_id}}

    async def update(self, model, where=None, data=None, **options):
        payload = {"where": where or {}, "data": data, **options}
        where, data = payload["where"], payload["data"]
        if model == "subscriptions":
            self.subscriptions[where["subscription_id"]].update(data)
            return {"data": {"updated_count": 1}}
        row = self.transactions.get(where["id"])
        if row is None or row["payment_status"] in where.get("payment_status__not_in", ()):
            return {"data": {"updated_count": 0}}
        row.update(data)
        return {"data": {"updated_count": 1}}


def _engine(status="pending"):
    # Row 1 is the one a Stripe checkout made: it holds the session's id.
    return FakeEngine(
        transactions=[{"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "payment_status": status, "transaction_id": "cs_1", "ipn_dump": {"session_id": "cs_1"}}],
        subscriptions=[{"subscription_id": "sub_1", "user_id": 7, "status": "active", "expires_on": None}],
    )


def _renewals(engine):
    return [t for t in engine.transactions.values() if t.get("transaction_type") == "subscription_renewal"]


# ---------------------------------------------------------------- Stripe renewals
SUBSCRIPTION = ("GET", "subscriptions/sub_1")


def _stripe(engine, subscription=None):
    """Every renewal here reads sub_1 to find the new period end, so the provider comes
    with that one call answered; `subscription` replaces the answer."""
    from kirak.payments.services.stripe import StripeProvider
    provider = StripeProvider(config={"secret_key": "sk_test_x"}, payments=FakePayments(engine))
    fake_stripe(provider, {SUBSCRIPTION: {"current_period_end": EXPIRY}
                           if subscription is None else subscription})
    return provider


INVOICE = {"id": "in_1", "payment_intent": "pi_9", "subscription": "sub_1", "amount_paid": 500, "customer_email": "a@b.co"}


class TestStripeRenewal:
    async def test_first_delivery_extends_the_subscription_and_records_the_renewal(self):
        engine = _engine()
        result = await _stripe(engine)._on_invoice_succeeded(dict(INVOICE))
        assert result["success"] is True and "already_processed" not in result
        assert len(_renewals(engine)) == 1
        assert engine.subscriptions["sub_1"]["expires_on"] is not None

    async def test_repeat_is_marked_already_processed_and_records_nothing_new(self):
        engine = _engine()
        provider = _stripe(engine)
        await provider._on_invoice_succeeded(dict(INVOICE))
        repeat = await provider._on_invoice_succeeded(dict(INVOICE))
        assert repeat["already_processed"] is True
        assert repeat["user_id"] == 7
        assert len(_renewals(engine)) == 1

    async def test_success_after_a_failed_attempt_on_the_same_invoice_is_a_new_renewal(self):
        """Stripe retries a failed invoice on the same payment_intent, so the failed attempt's
        transaction shares its transaction_id. It must not make the retry look like a repeat."""
        engine = _engine()
        engine.transactions["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0032"] = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0032", "payment_status": "failed", "transaction_id": "pi_9",
                                   "transaction_type": "subscription_renewal"}
        engine.subscriptions["sub_1"]["status"] = "PAYMENT_FAILED"
        result = await _stripe(engine)._on_invoice_succeeded(dict(INVOICE))
        assert result["success"] is True and "already_processed" not in result
        assert engine.subscriptions["sub_1"]["status"] == "active"
        assert [t["payment_status"] for t in _renewals(engine)].count("completed") == 1

    async def test_failure_before_the_transaction_is_saved_can_be_retried(self):
        engine = _engine()
        provider = _stripe(engine, subscription=RuntimeError("stripe is down"))
        failed = await provider._on_invoice_succeeded(dict(INVOICE))
        assert failed["success"] is False
        assert _renewals(engine) == []
        fake_stripe(provider, {SUBSCRIPTION: {"current_period_end": EXPIRY}})
        retry = await provider._on_invoice_succeeded(dict(INVOICE))
        assert retry["success"] is True and "already_processed" not in retry
        assert len(_renewals(engine)) == 1

    async def test_the_first_invoice_of_a_subscription_is_not_a_renewal(self):
        """Checkout completion records the first invoice under its invoice id; its
        invoice.payment_succeeded (billing_reason subscription_create) must not count again."""
        engine = _engine()
        result = await _stripe(engine)._on_invoice_succeeded(dict(INVOICE, billing_reason="subscription_create"))
        assert result["already_processed"] is True
        assert _renewals(engine) == []

    async def test_an_invoice_recorded_under_its_invoice_id_is_a_repeat(self):
        engine = _engine()
        engine.transactions["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f003c"] = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f003c", "payment_status": "completed", "transaction_id": "in_1"}
        result = await _stripe(engine)._on_invoice_succeeded(dict(INVOICE))
        assert result["already_processed"] is True
        assert _renewals(engine) == []

    async def test_basil_invoice_and_period_end_on_the_item(self):
        """API 2025-03-31.basil: the subscription id is under parent.subscription_details
        and current_period_end is on the subscription item."""
        engine = _engine()
        invoice = {k: v for k, v in INVOICE.items() if k not in ("subscription", "payment_intent")}
        invoice["parent"] = {"subscription_details": {"subscription": "sub_1"}}
        sub = {"items": {"data": [{"current_period_end": EXPIRY, "plan": {"interval": "year", "interval_count": 1}}]}}
        result = await _stripe(engine, subscription=sub)._on_invoice_succeeded(invoice)
        assert result["success"] is True and len(_renewals(engine)) == 1
        assert engine.subscriptions["sub_1"]["expires_on"].timestamp() == EXPIRY

    async def test_failure_saving_the_transaction_can_be_retried(self):
        engine = _engine()
        provider = _stripe(engine)
        engine.fail_create = True
        failed = await provider._on_invoice_succeeded(dict(INVOICE))
        assert failed["success"] is False
        engine.fail_create = False
        retry = await provider._on_invoice_succeeded(dict(INVOICE))
        assert retry["success"] is True and "already_processed" not in retry


class TestStripePeriodEnd:
    @pytest.mark.parametrize("interval, count, expected", [
        ("month", 1, "2026-02-28"), ("year", 1, "2027-01-31"), ("week", 2, "2026-02-14"), ("day", 3, "2026-02-03"),
    ])
    def test_the_fallback_uses_the_plan_interval(self, interval, count, expected):
        from datetime import datetime, timezone

        from kirak.payments.services.stripe import _period_end
        anchor = int(datetime(2026, 1, 31, tzinfo=timezone.utc).timestamp())
        sub = {"billing_cycle_anchor": anchor, "items": {"data": [{"plan": {"interval": interval, "interval_count": count}}]}}
        assert _period_end(sub).date().isoformat() == expected


# ---------------------------------------------------------------- Razorpay renewals
def _razorpay(engine):
    pytest.importorskip("razorpay")
    from kirak.payments.services.razorpay import RazorpayProvider
    return RazorpayProvider(config={"key_id": "k", "key_secret": "s"}, payments=FakePayments(engine))


CHARGE = {"id": "pay_1", "subscription_id": "sub_1", "amount": 999, "email": "a@b.co"}


class TestRazorpayRenewal:
    async def test_first_delivery_extends_the_subscription_and_records_the_renewal(self):
        engine = _engine()
        provider = _razorpay(engine)
        with patch.object(provider.client.subscription, "fetch", return_value={"current_end": EXPIRY}):
            result = await provider._on_subscription_charged(dict(CHARGE))
        assert result["success"] is True and "already_processed" not in result
        assert len(_renewals(engine)) == 1
        assert engine.subscriptions["sub_1"]["expires_on"] is not None

    async def test_repeat_is_marked_already_processed(self):
        engine = _engine()
        provider = _razorpay(engine)
        with patch.object(provider.client.subscription, "fetch", return_value={"current_end": EXPIRY}):
            await provider._on_subscription_charged(dict(CHARGE))
            repeat = await provider._on_subscription_charged(dict(CHARGE))
        assert repeat["already_processed"] is True
        assert len(_renewals(engine)) == 1

    async def test_failure_saving_the_transaction_is_reported_and_can_be_retried(self):
        engine = _engine()
        provider = _razorpay(engine)
        engine.fail_create = True
        with patch.object(provider.client.subscription, "fetch", return_value={"current_end": EXPIRY}):
            failed = await provider._on_subscription_charged(dict(CHARGE))
            assert failed["success"] is False
            engine.fail_create = False
            retry = await provider._on_subscription_charged(dict(CHARGE))
        assert retry["success"] is True and "already_processed" not in retry
        assert len(_renewals(engine)) == 1


# ---------------------------------------------------------------- Stripe unpaid sessions
def _session(payment_status, **extra):
    return {"id": "cs_1", "mode": "payment", "payment_status": payment_status, "payment_intent": "pi_1",
            "metadata": {"db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}, "customer_details": {"email": "a@b.co"}, **extra}


def _event(event_type, session):
    return {"type": event_type, "data": {"object": session}}


def _hook_for(provider_cls, result, raw_type):
    """The hook Payments.handle_webhook would fire for this handler result."""
    return provider_cls.EVENT_MAP.get(result.get("event_type", raw_type))


class TestStripeUnpaidSession:
    async def test_unpaid_session_does_not_run_the_completed_hook(self):
        from kirak.payments.services.stripe import StripeProvider
        engine = _engine()
        result = await _stripe(engine)._dispatch_event(_event("checkout.session.completed", _session("unpaid")))
        assert result["success"] is True
        assert engine.transactions["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "pending"
        assert _hook_for(StripeProvider, result, "checkout.session.completed") is None

    async def test_paid_session_still_runs_the_completed_hook(self):
        from kirak.payments.services.stripe import StripeProvider
        result = await _stripe(_engine())._dispatch_event(_event("checkout.session.completed", _session("paid")))
        assert _hook_for(StripeProvider, result, "checkout.session.completed") == "payment_completed"

    async def test_delayed_payment_succeeding_completes_the_transaction_once(self):
        from kirak.payments.services.stripe import StripeProvider
        engine = _engine()
        provider = _stripe(engine)
        await provider._dispatch_event(_event("checkout.session.completed", _session("unpaid")))
        paid = _event("checkout.session.async_payment_succeeded", _session("paid"))
        first = await provider._dispatch_event(paid)
        repeat = await provider._dispatch_event(paid)
        assert engine.transactions["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "completed"
        assert "already_processed" not in first
        assert _hook_for(StripeProvider, first, paid["type"]) == "payment_completed"
        assert repeat["already_processed"] is True

    async def test_delayed_payment_failing_runs_the_failed_hook(self):
        from kirak.payments.services.stripe import StripeProvider
        engine = _engine()
        provider = _stripe(engine)
        await provider._dispatch_event(_event("checkout.session.completed", _session("unpaid")))
        failed = _event("checkout.session.async_payment_failed", _session("unpaid"))
        result = await provider._dispatch_event(failed)
        assert result["success"] is True
        assert engine.transactions["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "failed"
        assert _hook_for(StripeProvider, result, failed["type"]) == "payment_failed"

    async def test_late_failure_does_not_overwrite_a_completed_payment(self):
        engine = _engine("completed")
        await _stripe(engine)._dispatch_event(_event("checkout.session.async_payment_failed", _session("unpaid")))
        assert engine.transactions["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "completed"

    async def test_a_session_kirak_did_not_create_is_acknowledged(self):
        """No transaction reference means not Kirak's checkout, not an error."""
        session = {**_session("unpaid"), "metadata": {}}
        result = await _stripe(_engine())._dispatch_event(_event("checkout.session.async_payment_failed", session))
        assert result["already_processed"] is True


class TestConnectUnpaidSession:
    def _connect(self, engine):
        from kirak.payments.services.stripe_connect import StripeConnectProvider
        return StripeConnectProvider(config={"secret_key": "sk_test_x"}, payments=FakePayments(engine))

    def _session(self, status):
        return _session(status, metadata={"db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "stripe_account_id": "acct_1"})

    async def test_unpaid_session_does_not_run_the_completed_hook(self):
        from kirak.payments.services.stripe_connect import StripeConnectProvider
        engine = _engine()
        result = await self._connect(engine)._dispatch_connect_event(
            _event("checkout.session.completed", self._session("unpaid")))
        assert engine.transactions["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "pending"
        assert _hook_for(StripeConnectProvider, result, "checkout.session.completed") is None

    async def test_delayed_payment_succeeding_completes_the_transaction(self):
        from kirak.payments.services.stripe_connect import StripeConnectProvider
        engine = _engine()
        provider = self._connect(engine)
        raw = "checkout.session.async_payment_succeeded"
        result = await provider._dispatch_connect_event(_event(raw, self._session("paid")))
        assert engine.transactions["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "completed"
        assert _hook_for(StripeConnectProvider, result, raw) == "payment_completed"

    async def test_delayed_payment_failing_runs_the_failed_hook(self):
        from kirak.payments.services.stripe_connect import StripeConnectProvider
        engine = _engine()
        raw = "checkout.session.async_payment_failed"
        result = await self._connect(engine)._dispatch_connect_event(_event(raw, self._session("unpaid")))
        assert engine.transactions["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "failed"
        assert _hook_for(StripeConnectProvider, result, raw) == "payment_failed"

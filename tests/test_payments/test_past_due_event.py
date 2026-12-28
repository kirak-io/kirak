"""subscription_past_due: Stripe subscription.updated with status past_due/unpaid,
and Razorpay subscription.pending/halted, both report the neutral event
subscription_past_due instead of subscription_updated. Other statuses are unchanged."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from kirak.core.error_response import create_success_response
from kirak.payments.payments import Payments
from tests.test_payments.conftest import FakePayments

EXPIRY = 1_900_000_000


class FakeEngine:
    """One subscriptions table, upsert-by-subscription_id (mirrors test_subscription_plan_id.py)."""

    def __init__(self, subscriptions=None):
        self.subscriptions = {s["subscription_id"]: dict(s) for s in (subscriptions or [])}

    async def fetch(self, model, where=None, **options):
        params = {**(where or {}), **options}
        found = self.subscriptions.get(params.get("subscription_id")) if model == "subscriptions" else None
        return {"data": [found] if found else []}

    async def update(self, model, where=None, data=None, **options):
        payload = {"where": where or {}, "data": data, **options}
        where, data = payload["where"], payload["data"]
        if model == "subscriptions":
            self.subscriptions[where["subscription_id"]].update(data)
        return {"data": {"updated_count": 1}}


def _stripe_subscription(status):
    return {
        "id": "sub_1", "status": status,
        "items": {"data": [{"plan": {"interval_count": 1, "id": "price_pro"}}]},
        "current_period_end": EXPIRY,
    }


def _stripe_subscription_price_only(status, period_end=EXPIRY):
    """The same subscription without the legacy `plan` field: `price` carries the terms. `plan` is
    deprecated on a subscription item, so a payload shaped like this is the forward-compatible one."""
    item = {"price": {"id": "price_pro", "recurring": {"interval": "month", "interval_count": 1}}}
    subscription = {"id": "sub_1", "status": status, "items": {"data": [item]}}
    if period_end:
        subscription["current_period_end"] = period_end
    return subscription


class TestSubscriptionUpdatedWithoutTheLegacyPlan:
    """Reading items[0]["plan"] with a bare subscript turns its absence into success=False, which
    handle_webhook raises as a 500. Stripe retries a failing webhook and then gives up, so the
    subscription row would stay out of sync for good."""

    async def _run(self, subscription):
        from kirak.payments.services.stripe import StripeProvider
        engine = FakeEngine(subscriptions=[{
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "subscription_id": "sub_1", "user_id": 7, "status": "active",
            "plan_id": "price_pro", "expires_on": None, "payment_service": "stripe",
        }])
        provider = StripeProvider(config={"secret_key": "sk_test_x"}, payments=FakePayments(engine))
        result = await provider._on_subscription_updated(subscription)
        return result, engine.subscriptions["sub_1"]

    async def test_a_price_only_payload_is_processed(self):
        result, row = await self._run(_stripe_subscription_price_only("active"))
        assert result["success"] is True, result.get("error")
        assert row["plan_id"] == "price_pro"
        assert row["duration"] == 1

    async def test_the_legacy_plan_payload_still_works(self):
        result, row = await self._run(_stripe_subscription("active"))
        assert result["success"] is True, result.get("error")
        assert row["plan_id"] == "price_pro"
        assert row["duration"] == 1

    async def test_the_period_end_is_derived_from_price_when_stripe_sends_no_dates(self):
        """Without current_period_end, the end came from the billing anchor plus the item's
        interval, which only the legacy plan carried."""
        subscription = _stripe_subscription_price_only("active", period_end=None)
        subscription["billing_cycle_anchor"] = 1_700_000_000
        result, row = await self._run(subscription)
        assert result["success"] is True, result.get("error")
        assert row["expires_on"] is not None


class TestStripeSubscriptionUpdatedEventType:
    async def _run(self, status):
        from kirak.payments.services.stripe import StripeProvider
        engine = FakeEngine(subscriptions=[{
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "subscription_id": "sub_1", "user_id": 7, "status": "active",
            "plan_id": "price_pro", "expires_on": None, "payment_service": "stripe",
        }])
        provider = StripeProvider(config={"secret_key": "sk_test_x"}, payments=FakePayments(engine))
        result = await provider._on_subscription_updated(_stripe_subscription(status))
        assert result["success"] is True
        return result

    async def test_past_due_status_reports_the_past_due_event_type(self):
        result = await self._run("past_due")
        assert result["event_type"] == "customer.subscription.updated.past_due"

    async def test_unpaid_status_reports_the_past_due_event_type(self):
        result = await self._run("unpaid")
        assert result["event_type"] == "customer.subscription.updated.past_due"

    async def test_active_status_does_not_override_the_event_type(self):
        result = await self._run("active")
        assert "event_type" not in result

    async def test_trialing_status_does_not_override_the_event_type(self):
        result = await self._run("trialing")
        assert "event_type" not in result


class TestStripeEventMap:
    def test_past_due_event_type_maps_to_the_neutral_past_due_event(self):
        from kirak.payments.services.stripe import StripeProvider
        assert StripeProvider.EVENT_MAP["customer.subscription.updated.past_due"] == "subscription_past_due"

    def test_the_plain_subscription_updated_mapping_is_unchanged(self):
        from kirak.payments.services.stripe import StripeProvider
        assert StripeProvider.EVENT_MAP["customer.subscription.updated"] == "subscription_updated"


class TestRazorpayEventMap:
    def test_subscription_pending_maps_to_the_neutral_past_due_event(self):
        pytest.importorskip("razorpay")
        from kirak.payments.services.razorpay import RazorpayProvider
        assert RazorpayProvider.EVENT_MAP["subscription.pending"] == "subscription_past_due"

    def test_subscription_halted_maps_to_the_neutral_past_due_event(self):
        pytest.importorskip("razorpay")
        from kirak.payments.services.razorpay import RazorpayProvider
        assert RazorpayProvider.EVENT_MAP["subscription.halted"] == "subscription_past_due"

    def test_other_subscription_mappings_are_unchanged(self):
        pytest.importorskip("razorpay")
        from kirak.payments.services.razorpay import RazorpayProvider
        assert RazorpayProvider.EVENT_MAP["subscription.updated"] == "subscription_updated"
        assert RazorpayProvider.EVENT_MAP["subscription.activated"] == "subscription_updated"
        assert RazorpayProvider.EVENT_MAP["subscription.paused"] == "subscription_updated"
        assert RazorpayProvider.EVENT_MAP["subscription.resumed"] == "subscription_updated"


def _stub_provider_returning(event_map, event_type):
    provider = AsyncMock()
    provider.EVENT_MAP = event_map
    provider.handle_webhook = AsyncMock(
        return_value=create_success_response(data={"event_type": event_type})
    )
    return provider


class TestWebhookReportsThePastDueEvent:
    """End-to-end through Payments.handle_webhook, the same path the brief's design
    context describes: EVENT_MAP -> neutral_event() -> result["data"]["event"]."""

    async def _dispatch(self, event_map, event_type):
        p = Payments(kirak=None, kirak_instance=None)
        p._get_provider = MagicMock(return_value=_stub_provider_returning(event_map, event_type))
        return await p.handle_webhook({"service": "acme", "payload": b"{}", "signature": "sig"})

    async def test_stripe_past_due_event_type_reports_subscription_past_due(self):
        from kirak.payments.services.stripe import StripeProvider
        result = await self._dispatch(StripeProvider.EVENT_MAP, "customer.subscription.updated.past_due")
        assert result["data"]["event"] == "subscription_past_due"

    async def test_stripe_plain_update_still_reports_subscription_updated(self):
        from kirak.payments.services.stripe import StripeProvider
        result = await self._dispatch(StripeProvider.EVENT_MAP, "customer.subscription.updated")
        assert result["data"]["event"] == "subscription_updated"

    async def test_razorpay_pending_reports_subscription_past_due(self):
        pytest.importorskip("razorpay")
        from kirak.payments.services.razorpay import RazorpayProvider
        result = await self._dispatch(RazorpayProvider.EVENT_MAP, "subscription.pending")
        assert result["data"]["event"] == "subscription_past_due"

    async def test_razorpay_halted_reports_subscription_past_due(self):
        pytest.importorskip("razorpay")
        from kirak.payments.services.razorpay import RazorpayProvider
        result = await self._dispatch(RazorpayProvider.EVENT_MAP, "subscription.halted")
        assert result["data"]["event"] == "subscription_past_due"

    async def test_razorpay_plain_update_still_reports_subscription_updated(self):
        pytest.importorskip("razorpay")
        from kirak.payments.services.razorpay import RazorpayProvider
        result = await self._dispatch(RazorpayProvider.EVENT_MAP, "subscription.updated")
        assert result["data"]["event"] == "subscription_updated"

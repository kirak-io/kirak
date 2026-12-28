"""Regression tests: Razorpay subscription.charged webhook must be idempotent
against redelivery."""
from unittest.mock import patch

import pytest

razorpay = pytest.importorskip("razorpay", reason="razorpay not installed")


class _FakeKirakEngine:
    def __init__(self, subscription_rows=None, existing_transaction=False):
        self.created = []
        self._subscription_rows = subscription_rows or []
        self._existing_transaction = existing_transaction

    async def create(self, model, data, **options):
        payload = {"data": data, **options}
        self.created.append((model, payload["data"]))
        return {"data": {"id": len(self.created)}}

    async def update(self, model, where=None, data=None, **options):
        payload = {"where": where or {}, "data": data, **options}
        return {"data": {}}

    async def fetch(self, model, where=None, **options):
        params = {**(where or {}), **options}
        if model == "subscriptions":
            return {"data": self._subscription_rows}
        if model == "transactions":
            return {"data": [{"id": 1}] if self._existing_transaction else []}
        return {"data": []}


class _FakePayments:
    def __init__(self, subscription_rows=None, existing_transaction=False):
        self._kirak = _FakeKirakEngine(subscription_rows, existing_transaction)

    @property
    def logger(self):
        import logging
        return logging.getLogger("test")


def _provider(payments):
    from kirak.payments.services.razorpay import RazorpayProvider
    return RazorpayProvider(config={"key_id": "rzp_test_fake", "key_secret": "fake"}, payments=payments)


class TestSubscriptionChargedIdempotency:
    async def test_first_delivery_creates_transaction(self):
        payments = _FakePayments(
            subscription_rows=[{"user_id": 7, "subscription_id": "sub_1"}],
            existing_transaction=False,
        )
        provider = _provider(payments)
        with patch.object(provider.client.subscription, "fetch", return_value={}):
            result = await provider._on_subscription_charged({
                "id": "pay_abc", "subscription_id": "sub_1", "amount": 999,
            })
        assert result["success"] is True
        assert len(payments._kirak.created) == 1

    async def test_redelivered_webhook_does_not_duplicate_transaction(self):
        payments = _FakePayments(
            subscription_rows=[{"user_id": 7, "subscription_id": "sub_1"}],
            existing_transaction=True,
        )
        provider = _provider(payments)
        result = await provider._on_subscription_charged({
            "id": "pay_abc", "subscription_id": "sub_1", "amount": 999,
        })
        assert result["success"] is True
        assert result["message"] == "Already processed"
        assert payments._kirak.created == []

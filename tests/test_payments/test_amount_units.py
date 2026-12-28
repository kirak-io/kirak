"""Regression tests: every provider must store amount/net_amount as the raw
integer minor units it was given -- no /100 division."""
import logging

import pytest


class _FakeKirakEngine:
    def __init__(self):
        self.created = []

    async def create(self, model, data, **options):
        payload = {"data": data, **options}
        self.created.append((model, payload["data"]))
        return {"data": {"id": len(self.created)}}

    async def update(self, model, where=None, data=None, **options):
        payload = {"where": where or {}, "data": data, **options}
        return {"data": {}}

    async def fetch(self, model, where=None, **options):
        params = {**(where or {}), **options}
        return {"data": []}


class _FakePayments:
    def __init__(self):
        self._kirak = _FakeKirakEngine()

    @property
    def logger(self):
        return logging.getLogger("test")


@pytest.fixture()
def fake_payments():
    return _FakePayments()


class TestStripeAmountUnits:
    async def test_save_transaction_stores_minor_units_unchanged(self, fake_payments):
        from kirak.payments.services.stripe import StripeProvider
        provider = StripeProvider(config={"secret_key": "sk_test_fake"}, payments=fake_payments)
        await provider._save_transaction({
            "user_id": 1, "payment_status": "completed", "transaction_type": "one_time",
            "amount": 2999, "net_amount": 2999,
        })
        _, data = fake_payments._kirak.created[0]
        assert data["amount"] == 2999
        assert data["net_amount"] == 2999


class TestSquareAmountUnits:
    async def test_save_transaction_stores_minor_units_unchanged(self, fake_payments):
        pytest.importorskip("square", reason="square not installed")
        from kirak.payments.services.square import SquareProvider
        provider = SquareProvider(config={
            "access_token": "fake", "location_id": "loc1", "environment": "sandbox",
        }, payments=fake_payments)
        await provider._save_transaction({"user_id": 1, "amount": 1500, "net_amount": 1500})
        _, data = fake_payments._kirak.created[0]
        assert data["amount"] == 1500
        assert data["net_amount"] == 1500


class TestStripeConnectAmountUnits:
    async def test_save_transaction_stores_minor_units_unchanged(self, fake_payments):
        from kirak.payments.services.stripe_connect import StripeConnectProvider
        provider = StripeConnectProvider(config={"secret_key": "sk_test_fake"}, payments=fake_payments)
        await provider._save_transaction({
            "user_id": 1, "payment_status": "completed", "transaction_type": "one_time",
            "amount": 5000, "net_amount": 4500,
        })
        _, data = fake_payments._kirak.created[0]
        assert data["amount"] == 5000
        assert data["net_amount"] == 4500

"""payments_subscriptions.status is one set on every provider (Stripe's names): each provider maps
its gateway's statuses onto it, and a status outside the set is never stored."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kirak.core.exceptions import KirakException
from kirak.payments.payments import BILLING_SUBSCRIPTION_STATUSES, Payments
from kirak.payments.providers.base import PaymentProvider
from kirak.payments.services.flutterwave import FlutterwaveProvider
from kirak.payments.services.mercadopago import SUBSCRIPTION_STATUSES as MERCADOPAGO_STATUSES
from kirak.payments.services.paddle import PaddleProvider
from kirak.payments.services.paypal import PayPalProvider
from kirak.payments.services.paystack import PaystackProvider
from kirak.payments.services.razorpay import RazorpayProvider
from kirak.payments.services.square import SquareProvider
from kirak.payments.services.stripe import StripeProvider
from kirak.payments.utils.constants import SUBSCRIPTION_STATUSES

from .test_stripe_provider import _make_provider as _stripe

SUBSCRIPTION_PROVIDERS = [
    StripeProvider, PaddleProvider, PayPalProvider, PaystackProvider, RazorpayProvider, SquareProvider,
    FlutterwaveProvider,
]
ITEMS = {"data": [{"plan": {"id": "price_1", "interval_count": 1}}]}


def _bare(cls):
    provider = cls.__new__(cls)
    provider.payments = None
    return provider


@pytest.mark.parametrize("cls", SUBSCRIPTION_PROVIDERS, ids=lambda cls: cls.__name__)
def test_every_mapped_status_is_a_kirak_status(cls):
    assert set(cls.SUBSCRIPTION_STATUS_MAP.values()) <= SUBSCRIPTION_STATUSES


def test_mercado_pagos_own_table_maps_to_kirak_statuses():
    assert set(MERCADOPAGO_STATUSES.values()) <= SUBSCRIPTION_STATUSES


@pytest.mark.parametrize("cls, gateway, stored", [
    (StripeProvider, "incomplete_expired", "canceled"),
    (StripeProvider, "past_due", "past_due"),
    (PayPalProvider, "CANCELLED", "canceled"),
    (PayPalProvider, "SUSPENDED", "paused"),
    (PayPalProvider, "APPROVAL_PENDING", "incomplete"),
    (PaystackProvider, "non-renewing", "active"),
    (PaystackProvider, "attention", "past_due"),
    (PaystackProvider, "complete", "canceled"),
    (RazorpayProvider, "halted", "unpaid"),
    (RazorpayProvider, "pending", "past_due"),
    (RazorpayProvider, "authenticated", "trialing"),
    (SquareProvider, "DEACTIVATED", "canceled"),
    (FlutterwaveProvider, "cancelled", "canceled"),
    (PaddleProvider, "trialing", "trialing"),
], ids=lambda value: getattr(value, "__name__", str(value)))
def test_a_gateway_status_is_stored_as_kirak_names_it(cls, gateway, stored):
    assert _bare(cls)._subscription_status(gateway) == stored


async def test_an_unknown_status_is_never_stored():
    provider = _bare(StripeProvider)
    crud = SimpleNamespace(update=AsyncMock(), create=AsyncMock())
    provider.payments = SimpleNamespace(_kirak=crud, logger=MagicMock())

    await provider._kirak_update("subscriptions", {"subscription_id": "sub_1"}, {"status": "weird", "plan_id": "p"})
    await provider._kirak_create("subscriptions", {"subscription_id": "sub_2", "status": "weird"})

    assert crud.update.await_args.args == ("subscriptions", {"subscription_id": "sub_1"}, {"plan_id": "p"})
    assert crud.create.await_args.args[1]["status"] == "incomplete"


async def test_a_where_on_status_is_compared_with_kirak_names():
    provider = _bare(PayPalProvider)
    crud = SimpleNamespace(update=AsyncMock())
    provider.payments = SimpleNamespace(_kirak=crud)

    await provider._kirak_update("subscriptions", {"status__not_in": ["CANCELLED", "EXPIRED"]}, {"status": "active"})

    assert crud.update.await_args.args[1] == {"status__not_in": ["canceled", "canceled"]}


class TestStripe:
    async def test_a_deleted_subscription_is_canceled(self):
        provider = _stripe()
        provider._kirak_fetch = AsyncMock(return_value=[{"subscription_id": "sub_1", "user_id": "42"}])
        await provider._on_subscription_deleted({"id": "sub_1", "status": "canceled"})
        assert provider._kirak_update.await_args.kwargs["data"] == {"status": "canceled"}

    async def test_a_paused_collection_is_paused(self):
        provider = _stripe()
        provider._kirak_fetch = AsyncMock(return_value=[{"subscription_id": "sub_1"}])
        await provider._on_subscription_updated(
            {"id": "sub_1", "status": "active", "pause_collection": {"behavior": "void"}, "items": ITEMS})
        assert provider._kirak_update.await_args.kwargs["data"]["status"] == "paused"


@pytest.mark.parametrize("status", sorted(BILLING_SUBSCRIPTION_STATUSES))
async def test_a_subscription_that_can_still_charge_blocks_an_account_close(status):
    crud = SimpleNamespace(fetch=AsyncMock(side_effect=lambda model, _f, **_o: {
        "data": [{"subscription_id": "sub_1", "status": status}] if model == "subscriptions" else []}))
    with pytest.raises(KirakException) as exc:
        await Payments.check_account_close(SimpleNamespace(_kirak=crud), 7)
    assert exc.value.code == "ACTIVE_SUBSCRIPTION"


@pytest.mark.parametrize("status", ["incomplete", "canceled"])
async def test_a_subscription_that_cannot_charge_lets_the_account_close(status):
    crud = SimpleNamespace(fetch=AsyncMock(side_effect=lambda model, _f, **_o: {
        "data": [{"subscription_id": "sub_1", "status": status}] if model == "subscriptions" else []}))
    await Payments.check_account_close(SimpleNamespace(_kirak=crud), 7)

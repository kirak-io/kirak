# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""ensure_plan: the subscription plan a checkout charges, created at the gateway through Kirak.

initiate_payment charges the gateway plan named by subscription_plan_id and never an amount the
request carries, so a paid plan cannot be bought until that gateway object exists. Kirak could read
one but not create one, so every app selling subscriptions had to reach past the framework to set
its plans up.

The contract is find-or-create on a caller-supplied `key`, permanently: the same inputs always
resolve to the same gateway plan, however often it runs. That is deliberately not an idempotency
key -- Stripe keeps those 24 hours and then refuses them, which is what made the customer-creation
bug - but a durable identity stored on the object (Stripe's lookup_key).
"""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from kirak.core.exceptions import KirakException
from kirak.payments.payments import Payments

from .conftest import FakeCrud, FakePayments, fake_stripe, stripe_refusal

PRODUCT = {"id": "kirak_pro", "name": "Pro"}
PRICE = {"id": "price_1", "lookup_key": "kirak_pro_month_2900"}
PLAN = {
    "key": "kirak_pro_month_2900",
    "product_key": "kirak_pro",
    "name": "Pro",
    "amount": 2900,
    "currency": "usd",
    "interval": "month",
    "interval_count": 1,
}
MISSING = {"error": {"type": "invalid_request_error", "code": "resource_missing",
                     "message": "No such product: 'kirak_pro'"}}


def _stripe():
    from kirak.payments.services.stripe import StripeProvider
    return StripeProvider(config={"secret_key": "sk_test_x"}, payments=FakePayments(FakeCrud()))


def _payments(provider, plan_catalog=True):
    payments = Payments(kirak=None, kirak_instance=None)
    payments._kirak_instance = SimpleNamespace(manifest=SimpleNamespace(
        payments=SimpleNamespace(plan_catalog=plan_catalog, require_auth=False)))
    payments._get_provider = MagicMock(return_value=provider)
    return payments


async def _ensure(payments, params):
    from kirak.core.context import SYSTEM_USER
    from kirak.payments.operations.plan_catalog import _ensure_plan
    return await _ensure_plan(payments, "payments", params, dict(SYSTEM_USER))


class TestStripeEnsurePlan:
    async def test_creates_the_product_and_the_price(self):
        provider = _stripe()
        calls = fake_stripe(provider, {
            ("GET", "products/kirak_pro"): stripe_refusal(404, MISSING),
            ("POST", "products"): PRODUCT,
            ("GET", "prices"): {"data": []},
            ("POST", "prices"): PRICE,
        })
        answer = await provider.ensure_plan(dict(PLAN))
        assert answer["data"]["plan_id"] == "price_1"
        assert answer["data"]["created"] is True
        posted = next(c for c in calls if (c.method, c.path) == ("POST", "prices"))
        assert posted.params["unit_amount"] == 2900
        assert posted.params["currency"] == "usd"
        assert posted.params["lookup_key"] == PLAN["key"]
        assert posted.params["recurring"] == {"interval": "month", "interval_count": 1}
        assert posted.params["product"] == "kirak_pro"

    async def test_an_existing_price_is_reused_and_nothing_is_created(self):
        """The whole point: running it again must not make a second Price."""
        provider = _stripe()
        calls = fake_stripe(provider, {
            ("GET", "products/kirak_pro"): PRODUCT,
            ("GET", "prices"): {"data": [PRICE]},
        })
        answer = await provider.ensure_plan(dict(PLAN))
        assert answer["data"]["plan_id"] == "price_1"
        assert answer["data"]["created"] is False
        assert [c.path for c in calls if c.method == "POST"] == []

    async def test_the_price_is_searched_by_its_lookup_key(self):
        provider = _stripe()
        calls = fake_stripe(provider, {
            ("GET", "products/kirak_pro"): PRODUCT,
            ("GET", "prices"): {"data": [PRICE]},
        })
        await provider.ensure_plan(dict(PLAN))
        search = next(c for c in calls if (c.method, c.path) == ("GET", "prices"))
        assert search.params["lookup_keys"] == [PLAN["key"]]
        assert search.params["active"] is True

    async def test_an_existing_product_is_not_created_again(self):
        provider = _stripe()
        calls = fake_stripe(provider, {
            ("GET", "products/kirak_pro"): PRODUCT,
            ("GET", "prices"): {"data": []},
            ("POST", "prices"): PRICE,
        })
        await provider.ensure_plan(dict(PLAN))
        assert ("POST", "products") not in [(c.method, c.path) for c in calls]

    async def test_the_product_key_defaults_to_the_plan_key(self):
        provider = _stripe()
        params = {k: v for k, v in PLAN.items() if k != "product_key"}
        calls = fake_stripe(provider, {
            ("GET", f"products/{PLAN['key']}"): PRODUCT,
            ("GET", "prices"): {"data": [PRICE]},
        })
        await provider.ensure_plan(params)
        assert ("GET", f"products/{PLAN['key']}") in [(c.method, c.path) for c in calls]

    async def test_a_refusal_that_is_not_a_missing_product_is_not_swallowed(self):
        """Only resource_missing means "create it"; anything else must surface."""
        provider = _stripe()
        fake_stripe(provider, {("GET", "products/kirak_pro"): stripe_refusal(401)})
        with pytest.raises(KirakException):
            await provider.ensure_plan(dict(PLAN))


class TestTheOperationIsGatedInKirakJson:
    async def test_it_is_refused_unless_payments_plan_catalog_is_on(self):
        payments = _payments(_stripe(), plan_catalog=False)
        with pytest.raises(KirakException) as exc:
            await _ensure(payments, dict(PLAN))
        assert exc.value.code == "PLAN_CATALOG_DISABLED"
        assert "plan_catalog" in str(exc.value)

    async def test_it_runs_when_the_setting_is_on(self):
        provider = _stripe()
        fake_stripe(provider, {
            ("GET", "products/kirak_pro"): PRODUCT,
            ("GET", "prices"): {"data": [PRICE]},
        })
        answer = await _ensure(_payments(provider), dict(PLAN))
        assert answer["data"]["plan_id"] == "price_1"

    async def test_the_default_is_off(self):
        from kirak.core.manifest import PaymentsManifest
        assert PaymentsManifest().plan_catalog is False


class TestTheOperationChecksItsInputs:
    @pytest.mark.parametrize("missing", ["key", "name", "amount", "currency", "interval"])
    async def test_a_required_field_is_refused(self, missing):
        params = {k: v for k, v in PLAN.items() if k != missing}
        with pytest.raises(KirakException) as exc:
            await _ensure(_payments(_stripe()), params)
        assert exc.value.status_code == 400
        assert missing in str(exc.value)

    async def test_a_provider_without_the_capability_is_501(self):
        class NoPlanCatalog:
            instance_name = "acme"

        payments = _payments(NoPlanCatalog())
        with pytest.raises(KirakException) as exc:
            await _ensure(payments, dict(PLAN))
        assert exc.value.status_code == 501
        assert exc.value.code == "NOT_SUPPORTED"

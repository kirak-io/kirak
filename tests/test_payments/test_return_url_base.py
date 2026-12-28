# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A gateway sends the buyer's browser to success_url and cancel_url from its own site, so a path
("/payment/success", the default) is prefixed with the app's base_url before a provider gets it.
Without base_url it stays a path, and Stripe refuses it naming base_url."""
from types import SimpleNamespace

import pytest

from kirak.core.exceptions import KirakException
from kirak.core.manifest import PaymentsManifest
from kirak.payments.payments import Payments
from kirak.payments.providers.registry import create_payments_registry

from .conftest import FakeCrud, FakePayments

BASE = "https://api.shop.example"
PAYMENT = {"user_id": "42", "amount": 1000, "currency": "usd", "type": "one_time", "name": "Widget"}


def _configs(base_url, providers, **module):
    payments = Payments.__new__(Payments)
    payments._registry = create_payments_registry()
    manifest = PaymentsManifest(default_provider=next(iter(providers)), providers=providers, **module)
    payments._kirak_instance = SimpleNamespace(manifest=SimpleNamespace(payments=manifest, base_url=base_url))
    return payments._build_provider_set()._configs


def test_the_default_urls_are_prefixed_with_base_url():
    config = _configs(BASE, {"main": {"type": "stripe"}})["main"]
    assert config["success_url"] == f"{BASE}/payment/success"
    assert config["cancel_url"] == f"{BASE}/payment/cancel"


def test_module_and_instance_paths_are_prefixed_too():
    configs = _configs(BASE, {"a": {"type": "stripe"}, "b": {"type": "paypal", "success_url": "/done"}},
                       success_url="/paid")
    assert configs["a"]["success_url"] == f"{BASE}/paid"
    assert configs["b"]["success_url"] == f"{BASE}/done"


@pytest.mark.parametrize("url", ["https://shop.example/thanks", "//cdn.example/x", "thanks"])
def test_anything_but_a_path_is_left_as_it_is(url):
    config = _configs(BASE, {"main": {"type": "stripe", "success_url": url}})["main"]
    assert config["success_url"] == url


def test_connect_onboarding_urls_are_prefixed():
    config = _configs(BASE, {"market": {"type": "stripe_connect"}})["market"]
    assert config["refresh_url"] == f"{BASE}/connect/onboard/refresh"
    assert config["return_url"] == f"{BASE}/connect/onboard/return"


def test_without_base_url_a_path_stays_a_path():
    config = _configs("", {"main": {"type": "stripe"}})["main"]
    assert config["success_url"] == "/payment/success"


async def test_stripe_creates_a_checkout_with_the_prefixed_default():
    from kirak.payments.services.stripe import StripeProvider
    from .conftest import fake_stripe
    config = _configs(BASE, {"main": {"type": "stripe"}})["main"]
    provider = StripeProvider(config={**config, "secret_key": "sk_test_x"}, payments=FakePayments(FakeCrud()))
    calls = fake_stripe(provider, {("POST", "checkout/sessions"): {"id": "cs_1", "url": "https://x"}})
    await provider.initiate_payment(dict(PAYMENT))
    assert calls[0].params["success_url"].startswith(f"{BASE}/payment/success")
    assert calls[0].params["cancel_url"] == f"{BASE}/payment/cancel"


async def test_stripe_names_base_url_when_a_path_reaches_it():
    from kirak.payments.services.stripe import StripeProvider
    provider = StripeProvider(config={"secret_key": "sk_test_x"}, payments=FakePayments(FakeCrud()))
    with pytest.raises(KirakException) as exc:
        await provider.initiate_payment(dict(PAYMENT))
    assert "base_url" in str(exc.value)

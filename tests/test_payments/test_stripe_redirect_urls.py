# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Stripe sends the buyer's browser to success_url and cancel_url, so it refuses anything but an
absolute URL. Kirak's fallback is relative (DEFAULT_SUCCESS_URL, "/payment/success"), so an app that
never configured one has every checkout refused by Stripe with a message about a URL it never chose.

Kirak refuses it first instead, with the code and status Stripe's own refusal carried - callers see
what they saw before the SDK was dropped - but a message naming the setting to fix, and without
spending a round-trip or writing a transaction row for a checkout that cannot exist."""
import pytest

from kirak.core.exceptions import KirakException
from kirak.payments.utils.constants import DEFAULT_CANCEL_URL, DEFAULT_SUCCESS_URL

from .conftest import FakeCrud, FakePayments, fake_stripe

ABSOLUTE = "https://shop.example/thanks"
SESSION = {"id": "cs_1", "url": "https://checkout.stripe.com/cs_1"}
SETUP_SESSION = {"id": "cs_2", "url": "https://checkout.stripe.com/cs_2", "customer": "cus_1"}
CUSTOMER = {"id": "cus_1"}
PAYMENT = {"user_id": "42", "amount": 1000, "currency": "usd", "type": "one_time", "name": "Widget"}
CONSENT = {"text_version": "v1", "agreed_at": "2026-01-01T00:00:00Z", "ip": "1.2.3.4"}


def _stripe(**config):
    from kirak.payments.services.stripe import StripeProvider
    return StripeProvider(config={"secret_key": "sk_test_x", **config},
                          payments=FakePayments(FakeCrud()))


def _connect(**config):
    from kirak.payments.services.stripe_connect import StripeConnectProvider
    return StripeConnectProvider(config={"secret_key": "sk_test_x", **config},
                                 payments=FakePayments(FakeCrud()))


class TestCheckoutRefusesARelativeRedirect:
    async def test_the_shipped_default_is_refused(self):
        provider = _stripe()
        with pytest.raises(KirakException) as exc:
            await provider.initiate_payment(dict(PAYMENT))
        assert "success_url" in str(exc.value)
        assert DEFAULT_SUCCESS_URL in str(exc.value)
        assert exc.value.details["config_key"].endswith(".success_url")

    async def test_the_code_and_status_are_the_ones_stripe_itself_returned(self):
        """The SDK path reached Stripe and got a 400 STRIPE_ERROR. Refusing earlier must not change
        what a caller branches on."""
        provider = _stripe()
        with pytest.raises(KirakException) as exc:
            await provider.initiate_payment(dict(PAYMENT))
        assert exc.value.code == "STRIPE_ERROR"
        assert exc.value.status_code == 400

    async def test_a_configured_relative_url_is_refused_too(self):
        provider = _stripe(success_url="/thanks")
        with pytest.raises(KirakException):
            await provider.initiate_payment(dict(PAYMENT))

    async def test_a_relative_cancel_url_is_named_too(self):
        """A valid success_url does not excuse the cancel_url: Stripe refuses that one as well."""
        provider = _stripe(success_url=ABSOLUTE)
        with pytest.raises(KirakException) as exc:
            await provider.initiate_payment(dict(PAYMENT))
        assert "cancel_url" in str(exc.value)
        assert DEFAULT_CANCEL_URL in str(exc.value)
        assert exc.value.details["config_key"].endswith(".cancel_url")

    async def test_nothing_is_sent_to_stripe_when_the_url_is_refused(self):
        """The error has to come before the call, or a transaction row outlives a checkout that
        cannot exist."""
        provider = _stripe()
        calls = fake_stripe(provider, {("POST", "checkout/sessions"): SESSION})
        with pytest.raises(KirakException):
            await provider.initiate_payment(dict(PAYMENT))
        assert calls == []

    @pytest.mark.parametrize("scheme", ["https://shop.example/ok", "http://localhost:8000/ok"])
    async def test_an_absolute_url_is_accepted(self, scheme):
        provider = _stripe(success_url=scheme, cancel_url=scheme)
        calls = fake_stripe(provider, {("POST", "checkout/sessions"): SESSION})
        result = await provider.initiate_payment(dict(PAYMENT))
        assert result["status"] == "success"
        assert len(calls) == 1
        assert calls[0].params["success_url"].startswith(scheme)


class TestSetupSessionRefusesARelativeRedirect:
    async def test_the_default_is_refused(self):
        provider = _stripe()
        with pytest.raises(KirakException) as exc:
            await provider.start_payment_method_setup({"user_id": 42, "consent": dict(CONSENT)})
        assert "success_url" in str(exc.value)

    async def test_an_absolute_return_url_from_the_caller_is_enough(self):
        """start_payment_method_setup takes return_url, which overrides the configured value, so the
        check has to read what is actually sent rather than the configuration."""
        provider = _stripe(cancel_url=ABSOLUTE)
        calls = fake_stripe(provider, {("POST", "customers"): CUSTOMER,
                                       ("POST", "checkout/sessions"): SETUP_SESSION})
        result = await provider.start_payment_method_setup({
            "user_id": 42, "consent": dict(CONSENT), "return_url": ABSOLUTE})
        assert result["status"] == "success"
        assert [c for c in calls if c.path == "checkout/sessions"]


class TestConnectCheckoutRefusesARelativeRedirect:
    async def test_the_default_is_refused(self):
        provider = _connect()
        with pytest.raises(KirakException) as exc:
            await provider.initiate_payment({**PAYMENT, "connected_account_id": "acct_1"})
        assert "success_url" in str(exc.value)
        assert exc.value.code == "STRIPE_ERROR"

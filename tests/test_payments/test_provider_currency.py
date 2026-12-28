# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Existing providers route amounts through the currency helpers (F1c).

Stripe and Stripe Connect apply their currency special cases (ISK/UGX sent as
2-decimal; HUF/TWD need no override -- Stripe's current docs document the
"whole number" rule for those two as a manual-payout rule, not a charge
rule). Square and Razorpay already use ISO 4217 minor units for every
currency they support, so conversion is the identity. USD/GBP/INR amounts
are unchanged on initiate, refund and off-session charge -- only the
conversion path changed, not the values. Kirak's own `amount`/`net_amount`
columns, and the Stripe Connect platform fee returned/stored, always stay
in Kirak's ISO minor units, even when the gateway receives something else
(ISK/UGX): only the value actually sent to the gateway is converted.
"""
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kirak.payments.services.stripe_api import StripeApi

from .conftest import fake_stripe

CHECKOUT = ("POST", "checkout/sessions")
PAYMENT_INTENT = ("POST", "payment_intents")
REFUND = ("POST", "refunds")
SUBSCRIPTION = ("GET", "subscriptions/sub_1")


def _payments(fake_crud):
    return SimpleNamespace(_kirak=fake_crud, logger=logging.getLogger("kirak.test"))


# ---------------------------------------------------------------- Stripe
def _stripe(fake_crud):
    from kirak.payments.services.stripe import StripeProvider
    provider = StripeProvider.__new__(StripeProvider)
    provider.payments = _payments(fake_crud)
    provider.config = {"name": "stripe"}
    provider._api_key = "sk_test_fake"
    provider._api = StripeApi("sk_test_fake", timeout=10.0)
    provider.webhook_secret = "whsec_test"
    provider.success_url = "https://shop.example/payment/success"
    provider.cancel_url = "https://shop.example/payment/cancel"
    return provider


class TestStripeCurrencySpecialCases:
    async def test_isk_is_sent_times_100(self, fake_crud):
        provider = _stripe(fake_crud)
        calls = fake_stripe(provider, {CHECKOUT: {"id": "cs_1", "url": "https://checkout.stripe.com/cs_1"}})
        await provider.initiate_payment({
            "user_id": "42", "amount": 500, "currency": "isk", "type": "one_time", "name": "Widget",
        })
        unit_amount = calls[-1].params["line_items"][0]["price_data"]["unit_amount"]
        assert unit_amount == 50000
        # The stored row keeps Kirak's own ISO minor units, not what Stripe received.
        assert fake_crud.rows("transactions")[0]["amount"] == 500
        assert fake_crud.rows("transactions")[0]["net_amount"] == 500

    async def test_huf_sent_as_iso_minor(self, fake_crud):
        """HUF needs no override: docs.stripe.com/currencies documents a "whole
        number" rule for HUF/TWD, but for manual payouts, not charges."""
        provider = _stripe(fake_crud)
        calls = fake_stripe(provider, {CHECKOUT: {"id": "cs_2", "url": "https://checkout.stripe.com/cs_2"}})
        await provider.initiate_payment({
            "user_id": "42", "amount": 12345, "currency": "huf", "type": "one_time", "name": "Widget",
        })
        unit_amount = calls[-1].params["line_items"][0]["price_data"]["unit_amount"]
        assert unit_amount == 12345
        assert fake_crud.rows("transactions")[0]["amount"] == 12345

    async def test_invoice_succeeded_isk_amount_paid_converted(self, fake_crud):
        provider = _stripe(fake_crud)
        fake_crud.rows("subscriptions").append(
            {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "subscription_id": "sub_1", "user_id": 7, "status": "active", "expires_on": None, "payment_service": "stripe"}
        )
        invoice = {
            "id": "in_1", "payment_intent": "pi_9", "subscription": "sub_1",
            "amount_paid": 50000, "currency": "isk", "customer_email": "a@b.co",
        }
        fake_stripe(provider, {SUBSCRIPTION: {"current_period_end": 1_900_000_000}})
        await provider._on_invoice_succeeded(invoice)
        renewal = [t for t in fake_crud.rows("transactions") if t.get("transaction_type") == "subscription_renewal"][0]
        assert renewal["amount"] == 500
        assert renewal["net_amount"] == 500

    async def test_charge_refunded_isk_amount_converted_and_partial_detected(self, fake_crud):
        provider = _stripe(fake_crud)
        fake_crud.rows("transactions").append(
            {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "payment_status": "completed", "transaction_id": "pi_1", "payment_service": "stripe"}
        )
        charge = {
            "payment_intent": "pi_1", "id": "ch_1", "currency": "isk",
            "amount": 100000, "amount_refunded": 50000,
            "refunds": {"data": [{"id": "re_1", "amount": 50000}]},
        }
        result = await provider._on_charge_refunded(charge)
        assert result["payment_status"] == "partially_refunded"
        [entry] = fake_crud.rows("transactions")[0]["refunded_meta"]["refunds"]
        assert (entry["id"], entry["amount"]) == ("re_1", 500)

    async def test_activate_subscription_isk_amount_converted(self, fake_crud):
        provider = _stripe(fake_crud)
        session = {
            "id": "cs_1", "mode": "subscription", "amount_total": 50000, "currency": "isk",
            "metadata": {"user_id": "7", "subscription_plan_id": "price_pro"},
        }
        fake_stripe(provider, {SUBSCRIPTION: {
            "current_period_end": 1_900_000_000,
            "items": {"data": [{"plan": {"interval_count": 1, "id": "price_pro"}}]},
        }})
        await provider._activate_subscription(session, "sub_1", "a@b.co", 1)
        assert fake_crud.rows("subscriptions")[0]["amount"] == 500
        assert fake_crud.rows("subscriptions")[0]["net_amount"] == 500

    async def test_off_session_isk_pending_row_keeps_kirak_units(self, fake_crud):
        """The PENDING row keeps Kirak's own ISO minor units; only the amount sent
        to Stripe's PaymentIntent is converted."""
        provider = _stripe(fake_crud)
        method = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "gateway_method_id": "pm_1", "gateway_customer_id": "cus_1"}
        params = {
            "user_id": 42, "amount": 500, "currency": "ISK", "name": "Usage", "idempotency_key": "k1",
            "initiated_by": {"role": "system", "user_id": None}, "method": method,
        }
        calls = fake_stripe(provider, {PAYMENT_INTENT: {"id": "pi_1", "status": "succeeded"}})
        await provider.charge_off_session(params)
        assert calls[-1].params["amount"] == 50000
        assert fake_crud.rows("transactions")[0]["amount"] == 500


class TestUnknownCurrencyReadBack:
    """A currency no longer in ISO_EXPONENTS (BGN, withdrawn 2026-01-01) on a row made
    before the upgrade: webhook read-backs keep the gateway's amount as sent, with a
    warning, instead of failing the webhook -- as they already do without a currency."""

    async def test_invoice_succeeded_records_the_renewal(self, fake_crud, caplog):
        provider = _stripe(fake_crud)
        fake_crud.rows("subscriptions").append(
            {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "subscription_id": "sub_1", "user_id": 7, "status": "active", "expires_on": None, "payment_service": "stripe"}
        )
        invoice = {
            "id": "in_1", "payment_intent": "pi_9", "subscription": "sub_1",
            "amount_paid": 5000, "currency": "bgn", "customer_email": "a@b.co",
        }
        fake_stripe(provider, {SUBSCRIPTION: {"current_period_end": 1_900_000_000}})
        result = await provider._on_invoice_succeeded(invoice)
        assert result["success"] is True
        renewal = [t for t in fake_crud.rows("transactions") if t.get("transaction_type") == "subscription_renewal"][0]
        assert (renewal["amount"], renewal["currency"]) == (5000, "BGN")
        assert "BGN" in caplog.text

    async def test_charge_refunded_records_the_refund(self, fake_crud):
        provider = _stripe(fake_crud)
        fake_crud.rows("transactions").append(
            {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "payment_status": "completed", "transaction_id": "pi_1", "payment_service": "stripe"}
        )
        charge = {
            "payment_intent": "pi_1", "id": "ch_1", "currency": "bgn", "amount": 5000, "amount_refunded": 5000,
            "refunds": {"data": [{"id": "re_1", "amount": 5000}]},
        }
        result = await provider._on_charge_refunded(charge)
        assert result["payment_status"] == "refunded"
        [entry] = fake_crud.rows("transactions")[0]["refunded_meta"]["refunds"]
        assert entry["amount"] == 5000

    async def test_a_refund_with_an_amount_still_rejects_the_currency(self, fake_crud):
        provider = _stripe(fake_crud)
        from kirak.core.exceptions import KirakException
        with pytest.raises(KirakException) as ei:
            await provider.refund_payment({"payment_id": "pi_1", "amount": 500, "currency": "bgn"})
        assert ei.value.code == "UNSUPPORTED_CURRENCY"


class TestStripeUsdUnchanged:
    async def test_checkout_amount_is_unchanged(self, fake_crud):
        provider = _stripe(fake_crud)
        calls = fake_stripe(provider, {CHECKOUT: {"id": "cs_3", "url": "https://checkout.stripe.com/cs_3"}})
        await provider.initiate_payment({
            "user_id": "42", "amount": 1000, "currency": "usd", "type": "one_time", "name": "Widget",
        })
        assert calls[-1].params["line_items"][0]["price_data"]["unit_amount"] == 1000

    async def test_refund_amount_is_unchanged(self, fake_crud):
        provider = _stripe(fake_crud)
        calls = fake_stripe(provider, {REFUND: {"id": "re_1", "status": "succeeded"}})
        await provider.refund_payment({"payment_id": "pi_1", "amount": 500, "currency": "usd"})
        assert calls[-1].params["amount"] == 500

    async def test_off_session_amount_is_unchanged(self, fake_crud):
        provider = _stripe(fake_crud)
        method = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "gateway_method_id": "pm_1", "gateway_customer_id": "cus_1"}
        params = {
            "user_id": 42, "amount": 1500, "currency": "USD", "name": "Usage", "idempotency_key": "k1",
            "initiated_by": {"role": "system", "user_id": None}, "method": method,
        }
        calls = fake_stripe(provider, {PAYMENT_INTENT: {"id": "pi_1", "status": "succeeded"}})
        await provider.charge_off_session(params)
        assert calls[-1].params["amount"] == 1500


# ---------------------------------------------------------------- Stripe Connect
def _connect(fake_crud, merchant=None):
    from kirak.payments.services.stripe_connect import StripeConnectProvider
    provider = StripeConnectProvider.__new__(StripeConnectProvider)
    provider.payments = _payments(fake_crud)
    provider.config = {"name": "connect"}
    provider._api_key = "sk_test_fake"
    provider._api = StripeApi("sk_test_fake", timeout=10.0)
    provider.connect_webhook_secret = "whsec"
    provider.platform_webhook_secret = ""
    provider.success_url = "https://shop.example/payment/success"
    provider.cancel_url = "https://shop.example/payment/cancel"
    provider._resolve_merchant = AsyncMock(
        return_value=merchant or {"stripe_account_id": "acct_1", "charges_enabled": True, "platform_fee_percent": 5.0}
    )
    return provider


class TestStripeConnectApplicationFee:
    """The platform fee is a percentage of Kirak's own minor-unit amount, like
    every other amount in the API; only the value actually sent to Stripe is
    converted (F1c). Computing the fee on the gateway amount instead (an
    earlier version of this fix) could return a fee to the caller that was in
    Stripe's units, not Kirak's, and one that might not even end in "00" for
    ISK/UGX after rounding."""

    async def test_isk_checkout_fee_uses_the_gateway_amount(self, fake_crud):
        provider = _connect(fake_crud)
        calls = fake_stripe(provider, {CHECKOUT: {"id": "cs_1", "url": "https://checkout.stripe.com/cs_1"}})
        result = await provider.initiate_payment({
            "user_id": 42, "merchant_user_id": 99, "amount": 500, "currency": "isk", "name": "Order",
        })
        sent = calls[-1].params
        assert sent["line_items"][0]["price_data"]["unit_amount"] == 50000
        assert sent["payment_intent_data"]["application_fee_amount"] == 2500
        # The stored row and the response keep Kirak's own ISO minor units (25 = 5%
        # of 500 ISK), not what Stripe was actually charged (2500).
        assert fake_crud.rows("transactions")[0]["amount"] == 500
        assert result["data"]["application_fee_amount"] == 25

    async def test_isk_off_session_fee_uses_the_gateway_amount(self, fake_crud):
        provider = _connect(fake_crud)
        method = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "gateway_method_id": "pm_1", "gateway_customer_id": "cus_1"}
        params = {
            "user_id": 42, "merchant_user_id": 99, "amount": 500, "currency": "ISK", "name": "Usage",
            "idempotency_key": "k1", "initiated_by": {"role": "system", "user_id": None}, "method": method,
        }
        calls = fake_stripe(provider, {PAYMENT_INTENT: {"id": "pi_1", "status": "succeeded"}})
        await provider.charge_off_session(params)
        sent = calls[-1].params
        assert sent["amount"] == 50000
        assert sent["application_fee_amount"] == 2500

    async def test_usd_checkout_fee_is_unchanged(self, fake_crud):
        provider = _connect(fake_crud)
        calls = fake_stripe(provider, {CHECKOUT: {"id": "cs_2", "url": "https://checkout.stripe.com/cs_2"}})
        await provider.initiate_payment({
            "user_id": 42, "merchant_user_id": 99, "amount": 10000, "currency": "usd", "name": "Order",
        })
        assert calls[-1].params["payment_intent_data"]["application_fee_amount"] == 500


class TestStripeConnectCurrencyReadBack:
    async def test_charge_refunded_isk_amount_converted(self, fake_crud):
        provider = _connect(fake_crud)
        fake_crud.rows("transactions").append(
            {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "payment_status": "completed", "transaction_id": "pi_1", "payment_service": "connect"}
        )
        charge = {
            "payment_intent": "pi_1", "id": "ch_1", "currency": "isk",
            "amount": 100000, "amount_refunded": 50000,
            "refunds": {"data": [{"id": "re_1", "amount": 50000}]},
        }
        result = await provider._on_charge_refunded(charge)
        assert result["success"] is True
        [entry] = fake_crud.rows("transactions")[0]["refunded_meta"]["refunds"]
        assert (entry["id"], entry["amount"]) == ("re_1", 500)


# ---------------------------------------------------------------- Square
def _square(fake_crud):
    pytest.importorskip("square")
    from kirak.payments.services.square import SquareProvider
    provider = SquareProvider.__new__(SquareProvider)
    provider.payments = _payments(fake_crud)
    provider.config = {"name": "square"}
    provider.client = MagicMock()
    provider.location_id = "L1"
    provider.webhook_signature_key = "key"
    provider.webhook_notification_url = "https://example.com/payments/webhook/square"
    provider.success_url = "/payment/success"
    provider.cancel_url = "/payment/cancel"
    return provider


class TestSquareUsdUnchanged:
    async def test_payment_link_amount_is_unchanged(self, fake_crud):
        provider = _square(fake_crud)
        order_result = MagicMock(errors=None, order=MagicMock(id="order_1"))
        link_result = MagicMock(
            errors=None,
            payment_link=MagicMock(url="https://square.link/abc", id="link_1", order_id="order_1"),
        )
        provider.client.orders.create = MagicMock(return_value=order_result)
        provider.client.checkout.payment_links.create = MagicMock(return_value=link_result)
        await provider.initiate_payment({
            "user_id": "u1", "amount": 1000, "currency": "usd", "type": "one_time", "name": "Widget",
        })
        assert fake_crud.rows("transactions")[0]["amount"] == 1000

    async def test_refund_amount_is_unchanged(self, fake_crud):
        provider = _square(fake_crud)
        fake_result = MagicMock(errors=None, refund=MagicMock(id="rf_1", status="COMPLETED"))
        provider.client.refunds.refund_payment = MagicMock(return_value=fake_result)
        await provider.refund_payment({"payment_id": "p1", "amount": 500, "currency": "usd"})
        kwargs = provider.client.refunds.refund_payment.call_args.kwargs
        assert kwargs["amount_money"] == {"amount": 500, "currency": "USD"}

    async def test_refund_with_a_null_currency_uses_the_default(self, fake_crud):
        provider = _square(fake_crud)
        fake_result = MagicMock(errors=None, refund=MagicMock(id="rf_1", status="COMPLETED"))
        provider.client.refunds.refund_payment = MagicMock(return_value=fake_result)
        await provider.refund_payment({"payment_id": "p1", "amount": 500, "currency": None})
        kwargs = provider.client.refunds.refund_payment.call_args.kwargs
        assert kwargs["amount_money"] == {"amount": 500, "currency": "GBP"}

    async def test_off_session_amount_is_unchanged(self, fake_crud):
        provider = _square(fake_crud)
        method = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "gateway_method_id": "ccof:1", "gateway_customer_id": "C1"}
        params = {
            "user_id": 42, "amount": 1500, "currency": "USD", "name": "Usage", "idempotency_key": "k1",
            "initiated_by": {"role": "system", "user_id": None}, "method": method,
        }
        payment = SimpleNamespace(id="P1", status="COMPLETED", order_id="O1")
        provider.client.payments.create.return_value = SimpleNamespace(payment=payment, errors=None)
        await provider.charge_off_session(params)
        kwargs = provider.client.payments.create.call_args.kwargs
        assert kwargs["amount_money"] == {"amount": 1500, "currency": "USD"}


# ---------------------------------------------------------------- Razorpay
def _razorpay(fake_crud):
    pytest.importorskip("razorpay")
    from kirak.payments.services.razorpay import RazorpayProvider
    provider = RazorpayProvider.__new__(RazorpayProvider)
    provider.payments = _payments(fake_crud)
    provider.config = {"name": "razorpay"}
    provider.client = MagicMock()
    provider.key_id = "rzp_test"
    provider.key_secret = "secret"
    provider.webhook_secret = "whsec"
    provider.success_url = "/payment/success"
    provider.cancel_url = "/payment/cancel"
    return provider


class TestRazorpayUsdUnchanged:
    async def test_payment_link_amount_is_unchanged(self, fake_crud):
        provider = _razorpay(fake_crud)
        provider.client.payment_link.create = MagicMock(return_value={"id": "link_1", "short_url": "https://rzp.io/l1"})
        await provider.initiate_payment({
            "user_id": "u1", "amount": 1000, "currency": "usd", "type": "one_time", "name": "Order",
        })
        assert fake_crud.rows("transactions")[0]["amount"] == 1000

    async def test_payment_link_ipn_dump_keeps_the_kirak_unit_amount(self, fake_crud):
        provider = _razorpay(fake_crud)
        provider.client.payment_link.create = MagicMock(return_value={"id": "link_1", "short_url": "https://rzp.io/l1"})
        await provider.initiate_payment({
            "user_id": "u1", "amount": 1000, "currency": "inr", "type": "one_time", "name": "Order", "quantity": 3,
        })
        assert provider.client.payment_link.create.call_args[0][0]["amount"] == 3000
        assert fake_crud.rows("transactions")[0]["ipn_dump"]["amount"] == 1000

    async def test_refund_amount_is_unchanged(self, fake_crud):
        provider = _razorpay(fake_crud)
        provider.client.payment.refund = MagicMock(return_value={"id": "rfnd_1", "status": "processed"})
        await provider.refund_payment({"payment_id": "pay_1", "amount": 500, "currency": "usd"})
        args, _ = provider.client.payment.refund.call_args
        assert args[1]["amount"] == 500

    async def test_off_session_amount_is_unchanged(self, fake_crud):
        provider = _razorpay(fake_crud)
        method = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "gateway_method_id": "tok_1", "gateway_customer_id": "cust_1"}
        params = {
            "user_id": 42, "amount": 1500, "currency": "USD", "name": "Usage", "idempotency_key": "k1",
            "initiated_by": {"role": "system", "user_id": None}, "method": method,
        }
        provider.client.order.create = MagicMock(return_value={"id": "order_1"})
        provider.client.payment.createRecurring = MagicMock(return_value={"razorpay_payment_id": "pay_1"})
        await provider.charge_off_session(params)
        order_args = provider.client.order.create.call_args[0][0]
        payment_args = provider.client.payment.createRecurring.call_args[0][0]
        assert order_args["amount"] == 1500
        assert payment_args["amount"] == 1500

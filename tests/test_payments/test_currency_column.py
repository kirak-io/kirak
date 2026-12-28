# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""currency column (F1b): every provider's create paths write it, upper case,
on transactions/subscriptions rows, and a completed-payment webhook result
surfaces it. Amount unit conversion is out of scope here (F1c)."""
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from kirak.payments.services.stripe_api import StripeApi

from .conftest import fake_stripe

CHECKOUT = ("POST", "checkout/sessions")


def _payments(fake_crud):
    return SimpleNamespace(_kirak=fake_crud, logger=logging.getLogger("kirak.test"))


# ---------------------------------------------------------------- schema
def test_currency_column_is_on_transactions_and_subscriptions():
    import json
    from pathlib import Path

    models_path = Path(__file__).resolve().parents[2] / "kirak" / "payments" / "payments_models.json"
    models = json.loads(models_path.read_text())
    for model in ("transactions", "subscriptions"):
        field = models[model]["schema"]["currency"]
        assert field["type"] == "string"
        assert field["required"] is False
        assert field["max_length"] == 3


# ---------------------------------------------------------------- off-session (base.py)
def _off_session_provider(fake_crud):
    from kirak.payments.providers.base import PaymentProvider

    class _Provider(PaymentProvider):
        TYPE_NAME = "fake"

        async def initiate_payment(self, params):
            return {}

        async def verify_payment(self, params):
            return {}

        async def refund_payment(self, params):
            return {}

        async def handle_webhook(self, params):
            return {}

    return _Provider(config={"name": "main"}, payments=_payments(fake_crud))


class TestSaveOffSessionTransactionCurrency:
    async def test_stores_params_currency_upper_case(self, fake_crud):
        params = {
            "user_id": 42, "amount": 1500, "currency": "usd", "name": "Usage",
            "idempotency_key": "k1", "initiated_by": {"role": "system", "user_id": None},
            "method": {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "gateway_method_id": "pm_1"},
        }
        await _off_session_provider(fake_crud)._save_off_session_transaction(params)
        assert fake_crud.rows("transactions")[0]["currency"] == "USD"

    async def test_missing_currency_stores_none(self, fake_crud):
        params = {
            "user_id": 42, "amount": 1500, "name": "Usage",
            "idempotency_key": "k1", "initiated_by": {"role": "system", "user_id": None},
            "method": {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "gateway_method_id": "pm_1"},
        }
        await _off_session_provider(fake_crud)._save_off_session_transaction(params)
        assert fake_crud.rows("transactions")[0]["currency"] is None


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


class TestStripeCurrency:
    async def test_checkout_session_stores_upper_case_currency(self, fake_crud):
        provider = _stripe(fake_crud)
        fake_stripe(provider, {CHECKOUT: {"id": "cs_1", "url": "https://checkout.stripe.com/cs_1"}})
        await provider.initiate_payment({
            "user_id": "42", "amount": 1000, "currency": "usd", "type": "one_time", "name": "Widget",
        })
        assert fake_crud.rows("transactions")[0]["currency"] == "USD"

    async def test_invoice_succeeded_stores_currency_and_reports_it(self, fake_crud):
        provider = _stripe(fake_crud)
        fake_crud.rows("subscriptions").append(
            {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "subscription_id": "sub_1", "user_id": 7, "status": "active", "expires_on": None, "payment_service": "stripe"}
        )
        invoice = {
            "id": "in_1", "payment_intent": "pi_9", "subscription": "sub_1",
            "amount_paid": 500, "currency": "gbp", "customer_email": "a@b.co",
        }
        fake_stripe(provider, {("GET", "subscriptions/sub_1"): {"current_period_end": 1_900_000_000}})
        result = await provider._on_invoice_succeeded(invoice)
        renewal = [t for t in fake_crud.rows("transactions") if t.get("transaction_type") == "subscription_renewal"][0]
        assert renewal["currency"] == "GBP"
        assert result["currency"] == "GBP"

    async def test_checkout_completed_result_includes_currency(self, fake_crud):
        provider = _stripe(fake_crud)
        fake_crud.rows("transactions").append({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "payment_status": "pending", "payment_service": "stripe", "transaction_id": "cs_1"})
        session = {
            "id": "cs_1", "mode": "payment", "payment_status": "paid", "payment_intent": "pi_1",
            "currency": "eur", "metadata": {"db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"},
            "customer_details": {"email": "a@b.co"},
        }
        result = await provider._on_checkout_completed(session)
        assert result["currency"] == "EUR"

    async def test_unpaid_session_result_has_no_currency(self, fake_crud):
        """Not settled yet -- no completed-payment result to attach currency to."""
        provider = _stripe(fake_crud)
        fake_crud.rows("transactions").append({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "payment_status": "pending", "payment_service": "stripe", "transaction_id": "cs_1"})
        session = {
            "id": "cs_1", "mode": "payment", "payment_status": "unpaid", "payment_intent": "pi_1",
            "currency": "eur", "metadata": {"db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"},
            "customer_details": {"email": "a@b.co"},
        }
        result = await provider._on_checkout_completed(session)
        assert "currency" not in result


# ---------------------------------------------------------------- Stripe Connect
def _connect(fake_crud, merchant=None):
    from unittest.mock import AsyncMock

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


class TestStripeConnectCurrency:
    async def test_connect_checkout_stores_upper_case_currency(self, fake_crud):
        provider = _connect(fake_crud)
        fake_stripe(provider, {CHECKOUT: {"id": "cs_1", "url": "https://checkout.stripe.com/cs_1"}})
        await provider.initiate_payment({
            "user_id": 42, "merchant_user_id": 99, "amount": 1000, "currency": "usd", "name": "Order",
        })
        assert fake_crud.rows("transactions")[0]["currency"] == "USD"

    async def test_connect_checkout_completed_result_includes_currency(self, fake_crud):
        provider = _connect(fake_crud)
        fake_crud.rows("transactions").append({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "payment_status": "pending", "payment_service": "connect", "transaction_id": "cs_1"})
        session = {
            "id": "cs_1", "mode": "payment", "payment_status": "paid", "payment_intent": "pi_1",
            "currency": "eur", "metadata": {"db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "stripe_account_id": "acct_1"},
            "customer_details": {"email": "a@b.co"},
        }
        result = await provider._on_connect_checkout_completed(session)
        assert result["currency"] == "EUR"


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


class TestSquareCurrency:
    async def test_payment_link_stores_upper_case_currency(self, fake_crud):
        provider = _square(fake_crud)
        order_result = MagicMock(errors=None, order=MagicMock(id="order_1"))
        link_result = MagicMock(
            errors=None,
            payment_link=MagicMock(url="https://square.link/abc", id="link_1", order_id="order_1"),
        )
        provider.client.orders.create = MagicMock(return_value=order_result)
        provider.client.checkout.payment_links.create = MagicMock(return_value=link_result)
        await provider.initiate_payment({
            "user_id": "u1", "amount": 1000, "currency": "gbp", "type": "one_time", "name": "Widget",
        })
        assert fake_crud.rows("transactions")[0]["currency"] == "GBP"

    async def test_payment_updated_completed_result_includes_currency(self, fake_crud):
        provider = _square(fake_crud)
        fake_crud.rows("transactions").append(
            {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "payment_status": "processing", "payment_service": "square", "transaction_id": "order_1"}
        )
        payment = {
            "id": "p1", "order_id": "order_1", "status": "COMPLETED",
            "amount_money": {"amount": 1000, "currency": "GBP"},
        }
        result = await provider._on_payment_updated(payment)
        assert result["currency"] == "GBP"

    async def test_subscription_created_falls_back_to_the_transaction_currency(self, fake_crud):
        """The subscription entity itself carries no currency unless the price was
        overridden; the pending transaction's currency (set at initiate_payment) is
        what the subscriptions row should get."""
        provider = _square(fake_crud)
        fake_crud.rows("transactions").append(
            {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 7, "payment_status": "pending", "transaction_id": "order_1", "currency": "GBP", "payment_service": "square"}
        )
        subscription = {"id": "sub_1", "order_id": "order_1", "plan_id": "sqplan_pro", "status": "active"}
        await provider._on_subscription_created(subscription)
        assert fake_crud.rows("subscriptions")[0]["currency"] == "GBP"

    async def test_subscription_created_prefers_the_gateway_currency(self, fake_crud):
        """A price-overridden subscription reports its own currency, which wins over
        the (possibly different) currency the pending transaction was created with."""
        provider = _square(fake_crud)
        fake_crud.rows("transactions").append(
            {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 7, "payment_status": "pending", "transaction_id": "order_1", "currency": "GBP", "payment_service": "square"}
        )
        subscription = {
            "id": "sub_1", "order_id": "order_1", "plan_id": "sqplan_pro", "status": "active",
            "price_override_money": {"amount": 500, "currency": "eur"},
        }
        await provider._on_subscription_created(subscription)
        assert fake_crud.rows("subscriptions")[0]["currency"] == "EUR"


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


class TestRazorpayCurrency:
    async def test_payment_link_stores_upper_case_currency(self, fake_crud):
        provider = _razorpay(fake_crud)
        provider.client.payment_link.create = MagicMock(return_value={"id": "link_1", "short_url": "https://rzp.io/l1"})
        await provider.initiate_payment({
            "user_id": "u1", "amount": 50000, "currency": "inr", "type": "one_time", "name": "Order",
        })
        assert fake_crud.rows("transactions")[0]["currency"] == "INR"

    async def test_payment_captured_result_includes_currency(self, fake_crud):
        provider = _razorpay(fake_crud)
        fake_crud.rows("transactions").append(
            {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "processing", "payment_service": "razorpay"}
        )
        payment = {"id": "pay_1", "notes": {"db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}, "email": "a@b.co", "currency": "INR"}
        result = await provider._on_payment_captured(payment)
        assert result["currency"] == "INR"

    async def test_subscription_charged_stores_currency_and_reports_it(self, fake_crud):
        provider = _razorpay(fake_crud)
        fake_crud.rows("subscriptions").append(
            {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "subscription_id": "sub_1", "user_id": 7, "status": "active", "expires_on": None, "payment_service": "razorpay"}
        )
        payment = {"id": "pay_1", "subscription_id": "sub_1", "amount": 999, "currency": "inr", "email": "a@b.co"}
        with patch.object(provider.client.subscription, "fetch", return_value={"current_end": 1_900_000_000}):
            result = await provider._on_subscription_charged(payment)
        renewal = [t for t in fake_crud.rows("transactions") if t.get("transaction_type") == "subscription_renewal"][0]
        assert renewal["currency"] == "INR"
        assert result["currency"] == "INR"

    async def test_subscription_activated_falls_back_to_the_transaction_currency(self, fake_crud):
        """The subscription entity carries no currency of its own (that lives on the
        plan); the pending transaction's currency (set at initiate_payment) is what
        the subscriptions row should get."""
        provider = _razorpay(fake_crud)
        fake_crud.rows("transactions").append(
            {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 7, "payment_status": "pending", "transaction_id": "sub_1", "currency": "INR", "payment_service": "razorpay"}
        )
        await provider._on_subscription_activated({"id": "sub_1", "plan_id": "plan_1"})
        assert fake_crud.rows("subscriptions")[0]["currency"] == "INR"

    async def test_subscription_activated_prefers_the_gateway_currency(self, fake_crud):
        provider = _razorpay(fake_crud)
        fake_crud.rows("transactions").append(
            {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 7, "payment_status": "pending", "transaction_id": "sub_1", "currency": "INR", "payment_service": "razorpay"}
        )
        await provider._on_subscription_activated({"id": "sub_1", "plan_id": "plan_1", "currency": "usd"})
        assert fake_crud.rows("subscriptions")[0]["currency"] == "USD"


# ---------------------------------------------------------------- refunds on rows without currency
class TestRefundOnRowWithoutCurrency:
    async def test_refund_on_row_without_currency(self, fake_crud):
        """A row saved before this column existed (currency is NULL) must still
        record a refund without error."""
        from kirak.payments.providers.base import PaymentProvider

        class _Provider(PaymentProvider):
            TYPE_NAME = "fake"

            async def initiate_payment(self, params):
                return {}

            async def verify_payment(self, params):
                return {}

            async def refund_payment(self, params):
                return {}

            async def handle_webhook(self, params):
                return {}

        fake_crud.rows("transactions").append(
            {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "payment_status": "completed", "payment_service": "fake", "currency": None}
        )
        provider = _Provider(config={"name": "fake"}, payments=_payments(fake_crud))
        recorded = await provider._record_refund("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "re_1", 500, {"refund_id": "re_1"})
        assert recorded is True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "refunded"

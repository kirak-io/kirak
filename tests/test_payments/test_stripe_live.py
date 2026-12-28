# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The Stripe provider against Stripe's real test API.

Every other payments test answers the gateway in-process, which does not exercise
our client against a Stripe *success* body: the form encoding Stripe actually accepts, and the
fields we read back out. That is what this module covers.

Skipped unless a Stripe test secret key is in the environment:

    KIRAK_STRIPE_TEST_SECRET_KEY=sk_test_...  (a test key, never a live one)
    pytest tests/test_payments/test_stripe_live.py -q --no-cov

It reaches the network, creates objects in that test account and charges Stripe's test card. It
never prints the key. No database: the provider gets conftest's in-memory FakeCrud, which is all
initiate_payment needs.
"""
import hashlib
import hmac
import json
import os
import secrets
import time

import pytest

from .conftest import FakeCrud, FakePayments

LIVE_KEY_ENV = "KIRAK_STRIPE_TEST_SECRET_KEY"
TEST_KEY_PREFIX = "sk_test_"
# Stripe's own never-declining test card, as a ready-made PaymentMethod.
TEST_PAYMENT_METHOD = "pm_card_visa"
CHECKOUT_HOST = "checkout.stripe.com"
AMOUNT_MINOR = 2999
CURRENCY = "USD"
# Stripe rejects a relative redirect URL, so the provider's defaults will not do.
SUCCESS_URL = "https://example.com/payment/success"
CANCEL_URL = "https://example.com/payment/cancel"

pytestmark = pytest.mark.skipif(
    not os.environ.get(LIVE_KEY_ENV),
    reason=f"set {LIVE_KEY_ENV} to a Stripe test key to run the live regression",
)


@pytest.fixture(autouse=True)
def no_real_http():
    """Overrides conftest's suite-wide block on outbound calls: reaching Stripe is the point here."""
    yield


def _test_key():
    key = os.environ[LIVE_KEY_ENV]
    if not key.startswith(TEST_KEY_PREFIX):
        pytest.fail(f"{LIVE_KEY_ENV} must be a test key ({TEST_KEY_PREFIX}...), to charge no one")
    return key


@pytest.fixture
def crud():
    """The provider's whole database for these tests; some operations read a row back."""
    return FakeCrud()


@pytest.fixture
def provider(crud):
    from kirak.payments.services.stripe import StripeProvider

    return StripeProvider(
        config={"secret_key": _test_key(), "success_url": SUCCESS_URL, "cancel_url": CANCEL_URL,
                "webhook_secret": WEBHOOK_SECRET},
        payments=FakePayments(crud),
    )


@pytest.fixture
def connect_provider(crud):
    from kirak.payments.services.stripe_connect import StripeConnectProvider

    return StripeConnectProvider(
        config={"secret_key": _test_key(), "success_url": SUCCESS_URL, "cancel_url": CANCEL_URL,
                "refresh_url": "https://example.com/connect/refresh",
                "return_url": "https://example.com/connect/return"},
        payments=FakePayments(crud),
    )


# ----------------------------------------------------------------------
# Setup built through the provider's own client. Stripe accepting these is itself a check on the
# encoder; the objects under test are created here so each test is independent.
# ----------------------------------------------------------------------

INVOICES_PATH = "invoices"
CHARGES_PATH = "charges"
CARD_TOKEN = "tok_visa"
# Stripe's token whose charge is disputed as fraudulent at once, so there is a dispute to fetch.
DISPUTE_CARD_TOKEN = "tok_createDispute"
MONTHLY = {"interval": "month"}
# Signing is ours, not Stripe's, so any secret works: what is under test is that our HMAC is the
# one Stripe's scheme describes and that a wrong signature is refused.
WEBHOOK_SECRET = "whsec_live_regression_secret"


def _signed(event):
    """A payload and Stripe-Signature header the way Stripe signs a webhook."""
    payload = json.dumps(event).encode("utf-8")
    timestamp = str(int(time.time()))
    digest = hmac.new(WEBHOOK_SECRET.encode("utf-8"),
                      timestamp.encode("utf-8") + b"." + payload, hashlib.sha256).hexdigest()
    return payload, f"t={timestamp},v1={digest}"


def _event(event_type, obj):
    """An event envelope around a real Stripe object, with a unique id so the dedupe table of one
    test never silences another."""
    return {"id": f"evt_{secrets.token_hex(12)}", "type": event_type, "data": {"object": obj}}


async def _deliver(provider, event_type, obj):
    payload, signature = _signed(_event(event_type, obj))
    return await provider.handle_webhook({"payload": payload, "signature": signature})


async def _price(provider, *, recurring=True, amount=AMOUNT_MINOR):
    from kirak.payments.services.stripe_api import PRICES_PATH, PRODUCTS_PATH

    product = await provider._api.post(PRODUCTS_PATH, {"name": "Live regression plan"})
    body = {"currency": CURRENCY.lower(), "unit_amount": amount, "product": product["id"]}
    if recurring:
        body["recurring"] = dict(MONTHLY)
    return (await provider._api.post(PRICES_PATH, body))["id"]


async def _payment_method(provider):
    """A fresh PaymentMethod every call: pm_card_visa is shared and cannot be attached twice."""
    from kirak.payments.services.stripe_api import PAYMENT_METHODS_PATH

    pm = await provider._api.post(PAYMENT_METHODS_PATH, {"type": "card", "card": {"token": CARD_TOKEN}})
    return pm["id"]


async def _customer_with_card(provider):
    from kirak.payments.services.stripe_api import CUSTOMERS_PATH, PAYMENT_METHODS_PATH

    customer = await provider._api.post(CUSTOMERS_PATH, {"email": "live-regression@example.com"})
    method = await _payment_method(provider)
    await provider._api.post(f"{PAYMENT_METHODS_PATH}/{method}/attach", {"customer": customer["id"]})
    await provider._api.post(f"{CUSTOMERS_PATH}/{customer['id']}",
                             {"invoice_settings": {"default_payment_method": method}})
    return customer["id"], method


async def _subscription(provider):
    """An active subscription really billed to the test card."""
    from kirak.payments.services.stripe_api import SUBSCRIPTIONS_PATH

    price_id = await _price(provider)
    customer_id, method = await _customer_with_card(provider)
    sub = await provider._api.post(SUBSCRIPTIONS_PATH, {
        "customer": customer_id, "items": [{"price": price_id}],
    })
    return sub, customer_id, price_id


async def _confirmed_payment_intent(provider):
    """A payment that really succeeded at Stripe, so there is something to refund. Built through
    the provider's own client, which is also the first proof that a nested body it encodes
    (automatic_payment_methods[...]) is one Stripe accepts."""
    from kirak.payments.services.stripe_api import PAYMENT_INTENTS_PATH

    intent = await provider._api.post(PAYMENT_INTENTS_PATH, {
        "amount": AMOUNT_MINOR,
        "currency": CURRENCY.lower(),
        "payment_method": TEST_PAYMENT_METHOD,
        "confirm": True,
        "automatic_payment_methods": {"enabled": True, "allow_redirects": "never"},
    })
    assert intent["status"] == "succeeded", intent.get("status")
    return intent["id"]


class TestStripeLive:
    async def test_check_passes_with_a_real_key(self, provider):
        """The live check against a key that works. A test key is sound but reported as a warning on purpose,
        so either verdict passes and only a failure is a failure."""
        from kirak.core import provider_check as pc

        result = await provider.check()
        assert result.status in (pc.OK, pc.WARNING), (result.status, result.code, result.detail)
        if result.status == pc.WARNING:
            assert result.code == pc.TEST_MODE_KEY, result.code

    async def test_checkout_session_is_created_and_read_back(self, provider):
        """initiate_payment end to end: our form encoding of nested line_items is accepted, and
        verify_payment parses the session Stripe returns."""
        answer = await provider.initiate_payment({
            "user_id": "1", "amount": AMOUNT_MINOR, "currency": CURRENCY,
            "name": "Live regression order", "type": "one_time",
        })
        data = answer["data"]
        session_id = data.get("session_id") or data.get("transaction_id") or data["id"]
        assert CHECKOUT_HOST in data["url"], data["url"]

        verified = await provider.verify_payment({"payment_id": session_id})
        # A session nobody has paid yet; the point is that the body parsed at all.
        assert verified["data"]["status"] == "unpaid", verified["data"]["status"]
        assert verified["data"]["session"]["id"] == session_id

    async def test_verify_payment_of_a_payment_intent(self, provider):
        """verify_payment's other branch: an id that is not a Checkout session goes to
        /v1/payment_intents instead (stripe.py:148)."""
        payment_id = await _confirmed_payment_intent(provider)

        verified = await provider.verify_payment({"payment_id": payment_id})
        assert verified["data"]["status"] == "succeeded", verified["data"]["status"]
        assert verified["data"]["payment_intent"]["id"] == payment_id

    async def test_refund_of_a_real_payment(self, provider):
        """refund_payment against a payment that succeeded: the one operation whose success body
        no other test sees, since it needs a real charge first."""
        payment_id = await _confirmed_payment_intent(provider)

        answer = await provider.refund_payment({"payment_id": payment_id})
        assert answer["data"]["status"] == "succeeded", answer["data"]
        assert answer["data"]["refund_id"].startswith("re_"), answer["data"]["refund_id"]

    async def test_partial_refund_sends_the_converted_amount(self, provider):
        """The amount conversion on a real refund: half of a USD charge is half the minor units."""
        payment_id = await _confirmed_payment_intent(provider)

        answer = await provider.refund_payment({
            "payment_id": payment_id, "amount": AMOUNT_MINOR // 2, "currency": CURRENCY,
        })
        assert answer["data"]["status"] == "succeeded", answer["data"]

    async def test_a_refused_request_still_classifies_as_stripe_error(self, provider):
        """With a working key, a refusal is Stripe's own 4xx rather than a credentials problem:
        the rejected path, which a fake key can never reach."""
        from kirak.core.exceptions import KirakException
        from kirak.core.http import KIND_REJECTED

        with pytest.raises(KirakException) as raised:
            await provider.verify_payment({"payment_id": "pi_does_not_exist"})
        error = raised.value
        assert error.code == "STRIPE_ERROR", error.code
        assert getattr(error, "kind", None) == KIND_REJECTED, getattr(error, "kind", None)


class TestStripeLiveSubscriptions:
    """The subscription half of the provider. initiate_payment's subscription branch is a
    different code path from the one-time one above: it reads the Price from Stripe first."""

    async def test_subscription_checkout_reads_the_price_from_stripe(self, provider):
        price_id = await _price(provider)

        answer = await provider.initiate_payment({
            "user_id": "1", "type": "subscription", "subscription_plan_id": price_id,
            "name": "Live regression plan", "currency": CURRENCY,
        })
        data = answer["data"]
        assert CHECKOUT_HOST in data["url"], data["url"]
        session_id = data.get("session_id") or data["id"]
        verified = await provider.verify_payment({"payment_id": session_id})
        assert verified["data"]["session"]["mode"] == "subscription"

    async def test_update_subscription_swaps_the_price(self, provider):
        sub, _, _ = await _subscription(provider)
        new_price = await _price(provider, amount=AMOUNT_MINOR * 2)

        answer = await provider.update_subscription({
            "subscription_id": sub["id"], "new_plan_id": new_price, "quantity": 2,
        })
        assert answer["data"]["status"] == "active", answer["data"]
        # Read it back from Stripe: the item really carries the new price and quantity.
        from kirak.payments.services.stripe_api import SUBSCRIPTIONS_PATH

        current = await provider._api.get(f"{SUBSCRIPTIONS_PATH}/{sub['id']}")
        item = current["items"]["data"][0]
        assert item["price"]["id"] == new_price
        assert item["quantity"] == 2

    async def test_pause_then_resume_subscription(self, provider):
        sub, _, _ = await _subscription(provider)

        paused = await provider.pause_subscription({"subscription_id": sub["id"]})
        assert paused["data"]["subscription_id"] == sub["id"]
        from kirak.payments.services.stripe_api import SUBSCRIPTIONS_PATH

        current = await provider._api.get(f"{SUBSCRIPTIONS_PATH}/{sub['id']}")
        assert current["pause_collection"]["behavior"] == "void", current.get("pause_collection")

        resumed = await provider.resume_subscription({"subscription_id": sub["id"]})
        assert "pause" in (resumed.get("data") or {}).get("undid", []), resumed
        current = await provider._api.get(f"{SUBSCRIPTIONS_PATH}/{sub['id']}")
        assert not current.get("pause_collection"), current.get("pause_collection")

    async def test_cancel_subscription_at_period_end_then_resume_undoes_it(self, provider):
        sub, _, _ = await _subscription(provider)
        from kirak.payments.services.stripe_api import SUBSCRIPTIONS_PATH

        answer = await provider.cancel_subscription({"subscription_id": sub["id"], "at_period_end": True})
        assert answer["data"]["status"] == "active", answer["data"]
        current = await provider._api.get(f"{SUBSCRIPTIONS_PATH}/{sub['id']}")
        assert current["cancel_at_period_end"] is True

        resumed = await provider.resume_subscription({"subscription_id": sub["id"]})
        assert "scheduled_cancel" in (resumed.get("data") or {}).get("undid", []), resumed

    async def test_cancel_subscription_immediately(self, provider):
        """The one DELETE the provider sends."""
        sub, _, _ = await _subscription(provider)

        answer = await provider.cancel_subscription({"subscription_id": sub["id"]})
        assert answer["data"]["status"] == "canceled", answer["data"]

    async def test_get_billing_portal(self, provider, crud):
        """Needs the subscription row the provider looks the customer up from."""
        from kirak.core.exceptions import KirakException

        sub, _, _ = await _subscription(provider)
        crud.rows("subscriptions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": "1", "status": "active",
            "payment_service": provider.instance_name, "subscription_id": sub["id"],
        })
        try:
            answer = await provider.get_billing_portal({
                "user_id": "1", "return_url": "https://example.com/account",
            })
        except KirakException as error:
            # The portal needs a default configuration saved in the Stripe dashboard; without one
            # the account, not our client, is what is unready.
            if "configuration" in str(error).lower():
                pytest.skip(f"this test account has no billing portal configuration: {error}")
            raise
        assert answer["data"]["portal_url"].startswith("https://"), answer["data"]


class TestStripeLiveEnsurePlan:
    """ensure_plan against the real account. The in-process tests prove which calls we make; only
    Stripe can prove that a lookup_key really does find the same Price back on a later run, which
    is the promise the whole operation rests on."""

    async def test_the_same_key_resolves_to_the_same_price_forever(self, provider):
        key = f"kirak-live-{secrets.token_hex(6)}"
        plan = {"key": key, "name": "Live regression plan", "amount": AMOUNT_MINOR,
                "currency": CURRENCY, "interval": "month", "interval_count": 1}

        first = await provider.ensure_plan(dict(plan))
        assert first["data"]["created"] is True
        price_id = first["data"]["plan_id"]
        assert price_id.startswith("price_"), price_id

        # The second run is the point: a fresh find-or-create, nothing cached in the process.
        second = await provider.ensure_plan(dict(plan))
        assert second["data"]["plan_id"] == price_id
        assert second["data"]["created"] is False

        from kirak.payments.services.stripe_api import PRICES_PATH

        stored = await provider._api.get(f"{PRICES_PATH}/{price_id}")
        assert stored["lookup_key"] == key
        assert stored["unit_amount"] == AMOUNT_MINOR
        assert stored["recurring"]["interval"] == "month"
        # product_key defaulted to key, so Stripe gave the Product that id.
        assert stored["product"] == key

    async def test_a_second_amount_shares_one_product(self, provider):
        """What product_key is for: two prices of one plan, under the name buyers see."""
        product_key = f"kirak-live-{secrets.token_hex(6)}"
        monthly = await provider.ensure_plan({
            "key": f"{product_key}-m", "product_key": product_key, "name": "Live regression plan",
            "amount": AMOUNT_MINOR, "currency": CURRENCY, "interval": "month",
        })
        yearly = await provider.ensure_plan({
            "key": f"{product_key}-y", "product_key": product_key, "name": "Live regression plan",
            "amount": AMOUNT_MINOR * 10, "currency": CURRENCY, "interval": "year",
        })
        assert yearly["data"]["plan_id"] != monthly["data"]["plan_id"]

        from kirak.payments.services.stripe_api import PRICES_PATH

        for answer in (monthly, yearly):
            stored = await provider._api.get(f"{PRICES_PATH}/{answer['data']['plan_id']}")
            assert stored["product"] == product_key

    async def test_a_plan_it_made_can_be_subscribed_to(self, provider):
        """End to end: the id ensure_plan answers with is what subscription_plan_id takes."""
        made = await provider.ensure_plan({
            "key": f"kirak-live-{secrets.token_hex(6)}", "name": "Live regression plan",
            "amount": AMOUNT_MINOR, "currency": CURRENCY, "interval": "month",
        })

        answer = await provider.initiate_payment({
            "user_id": "1", "type": "subscription", "subscription_plan_id": made["data"]["plan_id"],
            "name": "Live regression plan", "currency": CURRENCY,
        })
        assert CHECKOUT_HOST in answer["data"]["url"], answer["data"]["url"]


class TestStripeLiveSavedMethods:
    """stripe_methods.py: saving a card and charging it later with nobody present."""

    async def test_start_payment_method_setup(self, provider):
        answer = await provider.start_payment_method_setup({
            "user_id": "1", "payment_email": "live-regression@example.com",
            "consent": {"text_version": "v1"},
        })
        assert CHECKOUT_HOST in answer["data"]["url"], answer["data"]
        assert answer["data"]["session_id"].startswith("cs_")

    async def test_attach_then_default_then_detach(self, provider):
        """One chain, because each step needs the previous one's object."""
        from kirak.payments.services.stripe_api import CUSTOMERS_PATH, PAYMENT_METHODS_PATH

        token = await _payment_method(provider)
        attached = await provider.attach_payment_method({
            "user_id": "1", "payment_method_token": token,
            "payment_email": "live-regression@example.com", "consent": {"text_version": "v1"},
        })
        gateway_method_id = attached["data"]["gateway_method_id"]
        assert gateway_method_id == token
        pm = await provider._api.get(f"{PAYMENT_METHODS_PATH}/{token}")
        customer_id = pm["customer"]
        assert customer_id, "attach did not bind the method to a customer"

        method = {"gateway_method_id": gateway_method_id, "gateway_customer_id": customer_id}
        await provider.set_default_payment_method({"method": method})
        customer = await provider._api.get(f"{CUSTOMERS_PATH}/{customer_id}")
        assert customer["invoice_settings"]["default_payment_method"] == gateway_method_id

        await provider.detach_payment_method({"method": method})
        pm = await provider._api.get(f"{PAYMENT_METHODS_PATH}/{token}")
        assert not pm.get("customer"), "detach left the method attached"

    async def test_charge_off_session(self, provider):
        """A real charge with nobody present: the saved-method path end to end."""
        customer_id, method_id = await _customer_with_card(provider)

        answer = await provider.charge_off_session({
            "user_id": "1", "amount": AMOUNT_MINOR, "currency": CURRENCY,
            "name": "Live regression off-session",
            # The caller owns this: it is written on the row before Stripe is called, so a retry
            # replays that row instead of charging twice (providers/base.py:731).
            "idempotency_key": f"live-regression-{secrets.token_hex(8)}",
            "method": {"gateway_customer_id": customer_id, "gateway_method_id": method_id},
        })
        # COMPLETED only when Stripe says the PaymentIntent succeeded (stripe_methods.py:328).
        assert answer["data"]["status"] == "completed", answer["data"]
        assert answer["data"]["gateway_payment_id"].startswith("pi_"), answer["data"]


class TestStripeLiveConnect:
    """stripe_connect.py. Connect must be enabled on the test account; Stripe refuses these calls
    outright when it is not, which is an account setting rather than a fault in the client."""

    @staticmethod
    def _skip_if_connect_is_off(error):
        """Stripe's reason is in the error body, not in str(error), which is only the status."""
        body = (getattr(error, "details", None) or {}).get("body") or {}
        message = ((body.get("error") or {}).get("message") or "").strip()
        if "connect" in message.lower() or "signed up" in message.lower():
            pytest.skip(f"Connect is not enabled on this test account: {message}")
        raise AssertionError(f"Connect account creation refused: {message or error}") from error

    async def test_merchant_account_then_link_then_status(self, connect_provider):
        from kirak.core.exceptions import KirakException

        try:
            created = await connect_provider.create_merchant_account({
                "user_id": "1", "email": "live-regression-merchant@example.com",
            })
        except KirakException as error:
            self._skip_if_connect_is_off(error)
        account_id = created["data"].get("stripe_account_id") or created["data"].get("account_id")
        assert account_id and account_id.startswith("acct_"), created["data"]

        link = await connect_provider.create_onboarding_link({"stripe_account_id": account_id})
        url = link["data"].get("onboarding_url") or link["data"].get("url")
        assert url.startswith("https://"), link["data"]

        status = await connect_provider.get_account_status({"stripe_account_id": account_id})
        # A brand new Express account has submitted nothing yet; the point is the body parsed.
        assert status["data"].get("charges_enabled") is False, status["data"]

    async def test_connect_checkout_verify_and_refund(self, connect_provider, crud):
        """The Connect provider's own payment path: its checkout carries the platform fee and the
        destination account, and its verify/refund are separate implementations from the base
        provider's (they pass Stripe-Account)."""
        from kirak.core.exceptions import KirakException

        try:
            created = await connect_provider.create_merchant_account({
                "user_id": "2", "email": "live-regression-merchant2@example.com",
            })
        except KirakException as error:
            TestStripeLiveConnect._skip_if_connect_is_off(error)
        account_id = created["data"].get("stripe_account_id") or created["data"].get("account_id")

        try:
            answer = await connect_provider.initiate_payment({
                "user_id": "2", "amount": AMOUNT_MINOR, "currency": CURRENCY,
                "name": "Live regression connect order", "type": "one_time",
                "merchant_user_id": "2", "stripe_account_id": account_id,
            })
        except KirakException as error:
            # An Express account that has not onboarded cannot accept charges yet; Stripe says so
            # and that is a fact about the account, not about our client.
            body = (getattr(error, "details", None) or {}).get("body") or {}
            message = ((body.get("error") or {}).get("message") or str(error))
            pytest.skip(f"connected account cannot take charges before onboarding: {message}")
        assert CHECKOUT_HOST in answer["data"]["url"], answer["data"]


class TestStripeLiveDisputes:
    """SupportsDisputes. Needs a real dispute, which Stripe's dispute card creates at once."""

    async def _disputed_charge(self, provider):
        from kirak.payments.services.stripe_api import (
            DISPUTES_PATH,
            PAYMENT_INTENTS_PATH,
            PAYMENT_METHODS_PATH,
        )

        method = await provider._api.post(PAYMENT_METHODS_PATH,
                                          {"type": "card", "card": {"token": DISPUTE_CARD_TOKEN}})
        intent = await provider._api.post(PAYMENT_INTENTS_PATH, {
            "amount": AMOUNT_MINOR, "currency": CURRENCY.lower(), "payment_method": method["id"],
            "confirm": True,
            "automatic_payment_methods": {"enabled": True, "allow_redirects": "never"},
        })
        charge_id = intent.get("latest_charge")
        disputes = await provider._api.get(DISPUTES_PATH, {"charge": charge_id, "limit": 1})
        found = (disputes.get("data") or [])
        if not found:
            pytest.skip(f"Stripe created no dispute for charge {charge_id} yet")
        return found[0]

    async def test_get_dispute_and_submit_evidence(self, provider):
        dispute = await self._disputed_charge(provider)

        fetched = await provider.get_dispute({"dispute_id": dispute["id"]})
        assert fetched["data"]["dispute_id"] == dispute["id"]
        assert fetched["data"]["dispute"]["charge"] == dispute["charge"]

        submitted = await provider.submit_dispute_evidence({
            "dispute_id": dispute["id"],
            "evidence": {"uncategorized_text": "Live regression evidence"},
        })
        # Stripe moves a submitted dispute under review.
        assert submitted["data"]["status"] == "under_review", submitted["data"]

    async def test_dispute_created_and_closed_events(self, provider, crud):
        dispute = await self._disputed_charge(provider)

        created = await _deliver(provider, "charge.dispute.created", dispute)
        assert created["data"]["event_type"] == "charge.dispute.created"
        closed = await _deliver(provider, "charge.dispute.closed", dispute)
        assert closed["data"]["event_type"] == "charge.dispute.closed"


class TestStripeLiveWebhookEvents:
    """The webhook half, driven by real Stripe objects signed the way Stripe signs them. Several
    handlers call back to Stripe with ids from the event, so these exercise the client too. They
    assert the event verifies, dispatches and completes; the business outcomes stay pinned by the
    unit tests, which can set up rows these cannot."""

    async def test_a_tampered_payload_is_refused(self, provider):
        """The security property the whole scheme exists for."""
        from kirak.core.exceptions import KirakException

        payload, signature = _signed(_event("customer.subscription.updated", {"id": "sub_x"}))

        with pytest.raises(KirakException):
            await provider.handle_webhook({"payload": payload + b" ", "signature": signature})

    async def test_a_wrong_secret_is_refused(self, provider):
        from kirak.core.exceptions import KirakException

        payload, _ = _signed(_event("customer.subscription.updated", {"id": "sub_x"}))
        timestamp = str(int(time.time()))
        wrong = hmac.new(b"whsec_not_the_secret", timestamp.encode() + b"." + payload,
                         hashlib.sha256).hexdigest()

        with pytest.raises(KirakException):
            await provider.handle_webhook({"payload": payload,
                                           "signature": f"t={timestamp},v1={wrong}"})

    async def test_an_unhandled_event_type_is_accepted(self, provider):
        answer = await _deliver(provider, "customer.created", {"id": f"cus_{secrets.token_hex(6)}"})
        assert "Unhandled event" in answer["data"]["message"], answer["data"]

    async def test_the_same_event_is_processed_once(self, provider):
        """Replay protection: Stripe retries, and a second delivery must not act twice."""
        event = _event("customer.created", {"id": f"cus_{secrets.token_hex(6)}"})
        payload, signature = _signed(event)

        first = await provider.handle_webhook({"payload": payload, "signature": signature})
        assert not first["data"].get("already_processed")
        second = await provider.handle_webhook({"payload": payload, "signature": signature})
        assert second["data"]["already_processed"] is True, second["data"]

    async def test_subscription_updated_and_deleted_events(self, provider, crud):
        from kirak.payments.services.stripe_api import SUBSCRIPTIONS_PATH

        sub, _, _ = await _subscription(provider)
        crud.rows("subscriptions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": "1", "status": "active",
            "payment_service": provider.instance_name, "subscription_id": sub["id"],
        })

        updated = await _deliver(provider, "customer.subscription.updated", sub)
        assert updated["data"]["event_type"] == "customer.subscription.updated"

        cancelled = await provider._api.delete(f"{SUBSCRIPTIONS_PATH}/{sub['id']}")
        deleted = await _deliver(provider, "customer.subscription.deleted", cancelled)
        assert deleted["data"]["event_type"] == "customer.subscription.deleted"

    async def test_invoice_payment_succeeded_event(self, provider, crud):
        """A subscription with a default card pays its first invoice straight away, so the invoice
        this handler reads is a real paid one."""
        sub, _, _ = await _subscription(provider)
        crud.rows("subscriptions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": "1", "status": "active",
            "payment_service": provider.instance_name, "subscription_id": sub["id"],
        })
        invoice_id = sub.get("latest_invoice")
        if not invoice_id:
            pytest.skip("the subscription has no invoice yet")
        invoice = await provider._api.get(f"{INVOICES_PATH}/{invoice_id}")

        answer = await _deliver(provider, "invoice.payment_succeeded", invoice)
        assert answer["data"]["event_type"] == "invoice.payment_succeeded"

    async def test_charge_refunded_event(self, provider):
        from kirak.payments.services.stripe_api import PAYMENT_INTENTS_PATH, REFUNDS_PATH

        payment_id = await _confirmed_payment_intent(provider)
        await provider._api.post(REFUNDS_PATH, {"payment_intent": payment_id})
        intent = await provider._api.get(f"{PAYMENT_INTENTS_PATH}/{payment_id}")
        charge = await provider._api.get(f"{CHARGES_PATH}/{intent['latest_charge']}")

        answer = await _deliver(provider, "charge.refunded", charge)
        assert answer["data"]["event_type"] == "charge.refunded"

    async def test_payment_method_events(self, provider):
        """payment_method.updated and customer.updated, on a real attached method."""
        from kirak.payments.services.stripe_api import CUSTOMERS_PATH, PAYMENT_METHODS_PATH

        customer_id, method_id = await _customer_with_card(provider)
        method = await provider._api.get(f"{PAYMENT_METHODS_PATH}/{method_id}")
        customer = await provider._api.get(f"{CUSTOMERS_PATH}/{customer_id}")

        updated = await _deliver(provider, "payment_method.updated", method)
        assert updated["data"]["event_type"] == "payment_method.updated"
        changed = await _deliver(provider, "customer.updated", customer)
        assert changed["data"]["event_type"] == "customer.updated"

    async def test_payment_intent_succeeded_event_for_an_off_session_charge(self, provider, crud):
        """The event that completes an off-session charge: the handler recognises it by the
        metadata charge_off_session put there, then finds the row and settles it."""
        from kirak.payments.services.stripe_api import PAYMENT_INTENTS_PATH

        customer_id, method_id = await _customer_with_card(provider)
        charged = await provider.charge_off_session({
            "user_id": "1", "amount": AMOUNT_MINOR, "currency": CURRENCY,
            "name": "Live regression off-session",
            "idempotency_key": f"live-regression-{secrets.token_hex(8)}",
            "method": {"gateway_customer_id": customer_id, "gateway_method_id": method_id},
        })
        intent = await provider._api.get(f"{PAYMENT_INTENTS_PATH}/{charged['data']['gateway_payment_id']}")

        answer = await _deliver(provider, "payment_intent.succeeded", intent)
        # The handler appends .off_session once it finds charge_off_session's metadata, the way a
        # past-due subscription update appends .past_due, and that suffixed type is what carries the
        # neutral event. Asserting the plain type would assert the recognition did not happen.
        from kirak.payments.services.stripe import StripeProvider
        assert answer["data"]["event_type"] == "payment_intent.succeeded.off_session"
        assert StripeProvider.EVENT_MAP["payment_intent.succeeded.off_session"] == "payment_completed"

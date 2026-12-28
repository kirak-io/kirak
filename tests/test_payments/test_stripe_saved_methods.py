# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Stripe: customers, saving methods (setup, while paying, token), webhooks."""
import hashlib
import hmac
import json
import logging
import time
from types import SimpleNamespace

import pytest

from kirak.payments.services.stripe import StripeProvider
from kirak.payments.services.stripe_api import StripeApi
from kirak.payments.services.stripe_methods import consent_from_metadata, consent_metadata
from kirak.payments.utils import method_store

from .conftest import fake_stripe, stripe_refusal

CONSENT = {"text_version": "v1", "agreed_at": "2026-09-23T00:00:00+00:00", "ip": "1.2.3.4", "user_agent": "ua"}
PM = {"id": "pm_1", "type": "card", "card": {"brand": "visa", "last4": "4242", "exp_month": 12, "exp_year": 2030}}
CUSTOMER = {"id": "cus_1", "email": "a@b.c"}
SESSION = {"id": "cs_1", "url": "https://checkout.stripe/cs_1"}
# The lookups a completed checkout does to find the card it was told to save.
SAVE_ROUTES = {
    ("GET", "customers/cus_1"): CUSTOMER,
    ("GET", "payment_intents/pi_1"): {"payment_method": "pm_1"},
    ("GET", "payment_methods/pm_1"): PM,
}
SETUP_ROUTES = {
    ("GET", "setup_intents/seti_1"): {"payment_method": "pm_1"},
    ("GET", "payment_methods/pm_1"): PM,
}
WEBHOOK_SECRET = "whsec_test"


def signed(payload: bytes, secret: str = WEBHOOK_SECRET) -> str:
    timestamp = int(time.time())
    digest = hmac.new(secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


def _provider(fake_crud):
    provider = StripeProvider.__new__(StripeProvider)
    provider.payments = SimpleNamespace(_kirak=fake_crud, logger=logging.getLogger("kirak.test"))
    provider.config = {"name": "stripe"}
    provider._api_key = "sk_test_fake"
    provider._api = StripeApi("sk_test_fake", timeout=10.0)
    provider.webhook_secret = "whsec_test"
    provider.success_url = "https://shop.example/payment/success"
    provider.cancel_url = "https://shop.example/payment/cancel"
    return provider


class TestTwoInstancesOnOneAccount:
    async def test_an_event_the_other_instance_saw_first_is_still_processed(self, fake_crud):
        """Stripe sends each event to both instances' endpoints; the one it is not for
        must not mark it processed for the one it is for."""
        fake_crud.rows("transactions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "user_id": "42", "payment_service": "eu", "payment_status": "pending",
            "transaction_id": "cs_eu_1", "amount": 1000, "quantity": 1, "ipn_dump": {},
        })
        us, eu = _provider(fake_crud), _provider(fake_crud)
        us.config, eu.config = {"name": "us"}, {"name": "eu"}
        event = {"id": "evt_1", "type": "checkout.session.completed", "data": {"object": {
            "id": "cs_eu_1", "mode": "payment", "payment_status": "paid", "payment_intent": "pi_1",
            "metadata": {"db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "user_id": "42"},
        }}}

        payload = json.dumps(event).encode()
        signature = signed(payload)
        ignored = await us.handle_webhook({"payload": payload, "signature": signature})
        completed = await eu.handle_webhook({"payload": payload, "signature": signature})

        assert ignored["data"]["already_processed"] is True
        assert completed["data"].get("already_processed") is not True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"


class TestConsentMetadata:
    def test_round_trip_drops_user_agent(self):
        metadata = consent_metadata(CONSENT)
        assert metadata == {"consent_text_version": "v1", "consent_agreed_at": CONSENT["agreed_at"], "consent_ip": "1.2.3.4"}
        assert consent_from_metadata(metadata) == {"text_version": "v1", "agreed_at": CONSENT["agreed_at"], "ip": "1.2.3.4"}


class TestCustomer:
    async def test_creates_once_per_user(self, fake_crud):
        provider = _provider(fake_crud)
        calls = fake_stripe(provider, {("POST", "customers"): CUSTOMER})
        first = await provider._stripe_customer_for(42, "a@b.c")
        second = await provider._stripe_customer_for(42, "a@b.c")
        assert first == second == "cus_1"
        assert len(calls) == 1
        # The key names the instance and the user; the rest is a digest of the parameters sent, so
        # a later call with a different email gets its own key rather than Stripe's 24-hour
        # refusal (test_the_customer_key_covers_the_parameters_it_sends).
        assert calls[0].idempotency_key.startswith("kirak-customer-stripe-42-")


class TestSetup:
    async def test_setup_session(self, fake_crud):
        provider = _provider(fake_crud)
        calls = fake_stripe(provider, {("POST", "customers"): CUSTOMER,
                                       ("POST", "checkout/sessions"): SESSION})
        result = await provider.start_payment_method_setup({"user_id": 42, "consent": CONSENT})
        sent = calls[-1].params
        assert sent["mode"] == "setup"
        assert sent["customer"] == "cus_1"
        assert sent["currency"] == "usd"
        assert sent["metadata"]["kirak_setup"] == "1"
        assert sent["metadata"]["consent_text_version"] == "v1"
        assert result["data"]["url"] == "https://checkout.stripe/cs_1"

    async def test_setup_session_completed_saves_the_method(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_customer(fake_crud, "stripe", "42", "cus_1")
        session = {"id": "cs_1", "mode": "setup", "customer": "cus_1", "setup_intent": "seti_1",
                   "metadata": {"user_id": "42", "kirak_setup": "1", **consent_metadata(CONSENT)}}
        fake_stripe(provider, dict(SETUP_ROUTES))
        result = await provider._on_checkout_completed(session)
        assert result["event_type"] == "payment_method.saved"
        assert "already_processed" not in result
        row = fake_crud.rows("payment_methods")[0]
        assert (row["gateway_method_id"], row["brand"], row["last4"], row["is_default"]) == ("pm_1", "visa", "4242", True)
        assert row["consent"]["text_version"] == "v1"
        assert fake_crud.rows("transactions") == []

    async def test_setup_session_redelivery_reports_no_event(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_customer(fake_crud, "stripe", "42", "cus_1")
        session = {"id": "cs_1", "mode": "setup", "customer": "cus_1", "setup_intent": "seti_1",
                   "metadata": {"user_id": "42", "kirak_setup": "1"}}
        fake_stripe(provider, dict(SETUP_ROUTES))
        await provider._on_checkout_completed(session)
        again = await provider._on_checkout_completed(session)
        assert again["already_processed"] is True
        assert len(fake_crud.rows("payment_methods")) == 1

    async def test_setup_session_of_a_method_saved_for_another_user_is_acknowledged(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_method(fake_crud, "stripe", "7", "pm_1")
        await method_store.save_customer(fake_crud, "stripe", "42", "cus_1")
        before = [dict(method) for method in fake_crud.rows("payment_methods")]
        session = {"id": "cs_1", "mode": "setup", "customer": "cus_1", "setup_intent": "seti_1",
                   "metadata": {"user_id": "42", "kirak_setup": "1"}}
        fake_stripe(provider, dict(SETUP_ROUTES))
        result = await provider._on_checkout_completed(session)
        assert result["success"] is True and result["already_processed"] is True
        assert fake_crud.rows("payment_methods") == before

    async def test_setup_session_of_another_database_saves_nothing(self, fake_crud):
        """Another Kirak database on the same Stripe account has its own user 42, with its
        own Stripe customer; its setup session must not save a card for ours."""
        provider = _provider(fake_crud)
        await method_store.save_customer(fake_crud, "stripe", "42", "cus_1")
        session = {"id": "cs_9", "mode": "setup", "customer": "cus_other_db", "setup_intent": "seti_9",
                   "metadata": {"user_id": "42", "kirak_setup": "1", "kirak_instance": "stripe"}}
        calls = fake_stripe(provider, {})
        result = await provider._on_checkout_completed(session)
        assert result["already_processed"] is True
        assert calls == []
        assert fake_crud.rows("payment_methods") == []

    async def test_setup_session_without_kirak_flag_is_ignored(self, fake_crud):
        """A setup-mode session Kirak did not start (no kirak_setup=1 metadata) must
        not be treated as a saved-method setup."""
        provider = _provider(fake_crud)
        await method_store.save_customer(fake_crud, "stripe", "42", "cus_1")
        session = {"id": "cs_1", "mode": "setup", "customer": "cus_1", "setup_intent": "seti_1",
                   "metadata": {"user_id": "42"}}
        result = await provider._on_checkout_completed(session)
        assert result == {"success": True, "message": "Setup session not started by Kirak"}
        assert fake_crud.rows("payment_methods") == []

    async def test_setup_session_is_tagged_with_the_instance(self, fake_crud):
        provider = _provider(fake_crud)
        calls = fake_stripe(provider, {("POST", "customers"): CUSTOMER,
                                       ("POST", "checkout/sessions"): SESSION})
        await provider.start_payment_method_setup({"user_id": 42, "consent": CONSENT})
        assert calls[-1].params["metadata"]["kirak_instance"] == "stripe"

    async def test_setup_session_of_another_instance_saves_nothing(self, fake_crud):
        """A stripe and a stripe_connect instance on one Stripe account both receive
        platform setup sessions; only the instance that started it may save."""
        provider = _provider(fake_crud)
        await method_store.save_customer(fake_crud, "stripe", "42", "cus_1")
        session = {"id": "cs_1", "mode": "setup", "customer": "cus_1", "setup_intent": "seti_1",
                   "metadata": {"user_id": "42", "kirak_setup": "1", "kirak_instance": "connect"}}
        fake_stripe(provider, dict(SETUP_ROUTES))
        result = await provider._on_checkout_completed(session)
        assert result == {"success": True, "message": "Handled by another instance", "already_processed": True}
        assert fake_crud.rows("payment_methods") == []


class TestSaveWhilePaying:
    async def test_checkout_asks_stripe_to_keep_the_method(self, fake_crud):
        provider = _provider(fake_crud)
        params = {"user_id": 42, "amount": 1000, "currency": "USD", "name": "Pro", "type": "one_time",
                  "save_payment_method": True, "consent": CONSENT}
        calls = fake_stripe(provider, {("POST", "customers"): CUSTOMER,
                                       ("POST", "checkout/sessions"): SESSION})
        await provider.initiate_payment(params)
        sent = calls[-1].params
        assert sent["customer"] == "cus_1"
        assert sent["payment_intent_data"] == {"setup_future_usage": "off_session"}
        assert sent["metadata"]["save_payment_method"] == "1"

    async def test_checkout_without_the_flag_is_unchanged(self, fake_crud):
        provider = _provider(fake_crud)
        params = {"user_id": 42, "amount": 1000, "currency": "USD", "name": "Pro", "type": "one_time"}
        calls = fake_stripe(provider, {("POST", "checkout/sessions"): SESSION})
        await provider.initiate_payment(params)
        sent = calls[-1].params
        assert "customer" not in sent
        assert "payment_intent_data" not in sent
        assert "payment_method_types" not in sent

    async def test_paid_checkout_saves_before_claiming(self, fake_crud):
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "pending", "transaction_id": "cs_1"})
        session = {"id": "cs_1", "mode": "payment", "customer": "cus_1", "payment_intent": "pi_1",
                   "payment_status": "paid", "metadata": {"user_id": "42", "db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001",
                   "save_payment_method": "1", **consent_metadata(CONSENT)}}
        fake_stripe(provider, dict(SAVE_ROUTES))
        result = await provider._on_checkout_completed(session)
        assert fake_crud.rows("payment_methods")[0]["gateway_method_id"] == "pm_1"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"
        assert "already_processed" not in result

    async def test_paid_checkout_of_a_method_saved_for_another_user_still_completes(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_method(fake_crud, "stripe", "7", "pm_1")
        before = [dict(method) for method in fake_crud.rows("payment_methods")]
        fake_crud.rows("transactions").append({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "pending", "transaction_id": "cs_1"})
        session = {"id": "cs_1", "mode": "payment", "customer": "cus_1", "payment_intent": "pi_1",
                   "payment_status": "paid", "metadata": {"user_id": "42", "db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001",
                   "save_payment_method": "1"}}
        fake_stripe(provider, dict(SAVE_ROUTES))
        await provider._on_checkout_completed(session)
        assert fake_crud.rows("payment_methods") == before
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_saving_checkout_is_tagged_with_the_instance(self, fake_crud):
        provider = _provider(fake_crud)
        params = {"user_id": 42, "amount": 1000, "currency": "USD", "name": "Pro", "type": "one_time",
                  "save_payment_method": True, "consent": CONSENT}
        calls = fake_stripe(provider, {("POST", "customers"): CUSTOMER,
                                       ("POST", "checkout/sessions"): SESSION})
        await provider.initiate_payment(params)
        assert calls[-1].params["metadata"]["kirak_instance"] == "stripe"

    async def test_checkout_of_another_instance_does_not_save(self, fake_crud):
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "pending", "transaction_id": "cs_1"})
        session = {"id": "cs_1", "mode": "payment", "customer": "cus_1", "payment_intent": "pi_1",
                   "payment_status": "paid", "metadata": {"user_id": "42", "db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001",
                   "save_payment_method": "1", "kirak_instance": "other"}}
        fake_stripe(provider, dict(SAVE_ROUTES))
        await provider._on_checkout_completed(session)
        assert fake_crud.rows("payment_methods") == []

    async def test_checkout_of_a_connect_transaction_is_left_alone(self, fake_crud):
        """A stripe and a stripe_connect instance on one account both receive the
        platform's checkout events; a Connect checkout's row is not ours to write."""
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append(
            {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "pending", "payment_service": "connect"}
        )
        session = {"id": "cs_1", "mode": "payment", "customer": None, "payment_intent": "pi_1",
                   "payment_status": "paid", "metadata": {"user_id": "42", "db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}}
        result = await provider._on_checkout_completed(session)
        assert result == {"success": True, "message": "Handled by another instance", "already_processed": True}
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_async_failure_of_a_connect_transaction_is_left_alone(self, fake_crud):
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append(
            {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "pending", "payment_service": "connect"}
        )
        session = {"id": "cs_1", "metadata": {"db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}}
        result = await provider._on_checkout_async_failed(session)
        assert result == {"success": True, "message": "Handled by another instance", "already_processed": True}
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_checkout_of_its_own_transaction_completes(self, fake_crud):
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append(
            {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "pending", "payment_service": "stripe", "transaction_id": "cs_1"}
        )
        session = {"id": "cs_1", "mode": "payment", "customer": None, "payment_intent": "pi_1",
                   "payment_status": "paid", "metadata": {"user_id": "42", "db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}}
        result = await provider._on_checkout_completed(session)
        assert result["success"] is True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_retried_completion_after_settlement_does_not_resave(self, fake_crud):
        """A completion redelivered after the card was detached must not reactivate it."""
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "completed", "transaction_id": "pi_1", "ipn_dump": {"session_id": "cs_1"}})
        session = {"id": "cs_1", "mode": "payment", "customer": "cus_1", "payment_intent": "pi_1",
                   "payment_status": "paid", "metadata": {"user_id": "42", "db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001",
                   "save_payment_method": "1"}}
        fake_stripe(provider, dict(SAVE_ROUTES))
        result = await provider._on_checkout_completed(session)
        assert fake_crud.rows("payment_methods") == []
        assert result["already_processed"] is True


class TestAttachDetachDefault:
    async def test_attach_token(self, fake_crud):
        provider = _provider(fake_crud)
        calls = fake_stripe(provider, {("POST", "customers"): CUSTOMER,
                                       ("POST", "payment_methods/pm_1/attach"): PM})
        result = await provider.attach_payment_method({"user_id": 42, "payment_method_token": "pm_1", "consent": CONSENT})
        assert calls[-1].params == {"customer": "cus_1"}
        assert result["data"]["gateway_method_id"] == "pm_1"
        assert result["data"]["payment_method_id"] == fake_crud.rows("payment_methods")[0]["id"]

    async def test_attaching_a_method_saved_for_another_user_is_a_409(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_method(fake_crud, "stripe", "7", "pm_1")
        fake_stripe(provider, {("POST", "customers"): CUSTOMER,
                               ("POST", "payment_methods/pm_1/attach"): PM})
        with pytest.raises(method_store.MethodOwnedByAnotherUser) as exc:
            await provider.attach_payment_method({"user_id": 42, "payment_method_token": "pm_1", "consent": CONSENT})
        assert exc.value.status_code == 409
        assert [row["user_id"] for row in fake_crud.rows("payment_methods")] == ["7"]

    async def test_the_customer_key_covers_the_parameters_it_sends(self, fake_crud):
        """Stripe keeps an idempotency key for 24 hours and refuses it with any other parameters.
        A key fixed to the user alone therefore turns a changed email into a day of refused card
        saves, while still having to collapse two concurrent first saves into one customer."""
        from .conftest import FakeCrud

        first = _provider(fake_crud)
        calls = fake_stripe(first, {("POST", "customers"): CUSTOMER,
                                    ("POST", "payment_methods/pm_1/attach"): PM})
        await first.attach_payment_method({"user_id": 42, "payment_method_token": "pm_1",
                                           "payment_email": "a@b.c", "consent": CONSENT})
        # Another database for the same user, so no saved customer row short-circuits the call.
        second = _provider(FakeCrud())
        calls_again = fake_stripe(second, {("POST", "customers"): CUSTOMER,
                                           ("POST", "payment_methods/pm_1/attach"): PM})
        await second.attach_payment_method({"user_id": 42, "payment_method_token": "pm_1",
                                           "payment_email": "a@b.c", "consent": CONSENT})
        third = _provider(FakeCrud())
        calls_new_email = fake_stripe(third, {("POST", "customers"): CUSTOMER,
                                              ("POST", "payment_methods/pm_1/attach"): PM})
        await third.attach_payment_method({"user_id": 42, "payment_method_token": "pm_1",
                                           "payment_email": "changed@b.c", "consent": CONSENT})

        def key_of(recorded):
            return next(c.idempotency_key for c in recorded if c.path == "customers")

        # The same request keeps one key, so concurrent first saves still collapse.
        assert key_of(calls) == key_of(calls_again)
        # A different email is a different request, so it must not reuse the key.
        assert key_of(calls) != key_of(calls_new_email)

    async def test_a_refusal_keeps_stripes_own_reason(self, fake_crud):
        """These four operations answer a refusal with a KirakException of their own, built from
        the error's message. With the SDK that message was Stripe's; a GatewayError's is only
        "STRIPE error (HTTP 400)", so without its reason the caller loses why it failed."""
        from kirak.core.exceptions import KirakException

        provider = _provider(fake_crud)
        refusal = stripe_refusal(400, {"error": {"message": "No such PaymentMethod: pm_1"}})
        fake_stripe(provider, {("POST", "customers"): CUSTOMER,
                               ("POST", "payment_methods/pm_1/attach"): refusal})

        with pytest.raises(KirakException) as exc:
            await provider.attach_payment_method({
                "user_id": 42, "payment_method_token": "pm_1", "consent": CONSENT,
            })
        assert exc.value.code == "STRIPE_ERROR"
        assert exc.value.status_code == 400
        assert "No such PaymentMethod: pm_1" in str(exc.value)
        # The vendor's status stays available to the log, as it is everywhere else in the provider.
        assert exc.value.details.get("status") == 400

    async def test_detach(self, fake_crud):
        provider = _provider(fake_crud)
        calls = fake_stripe(provider, {("POST", "payment_methods/pm_1/detach"): PM})
        await provider.detach_payment_method({"method": {"gateway_method_id": "pm_1"}})
        assert [(c.method, c.path) for c in calls] == [("POST", "payment_methods/pm_1/detach")]

    async def test_set_default(self, fake_crud):
        provider = _provider(fake_crud)
        calls = fake_stripe(provider, {("POST", "customers/cus_1"): CUSTOMER})
        await provider.set_default_payment_method({"method": {"gateway_method_id": "pm_1", "gateway_customer_id": "cus_1"}})
        assert calls[0].params == {"invoice_settings": {"default_payment_method": "pm_1"}}


class TestMethodWebhooks:
    async def test_detached_revokes_once(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_method(fake_crud, "stripe", 42, "pm_1")
        first = await provider._dispatch_event({"type": "payment_method.detached", "data": {"object": {"id": "pm_1"}}})
        second = await provider._dispatch_event({"type": "payment_method.detached", "data": {"object": {"id": "pm_1"}}})
        assert "already_processed" not in first
        assert second["already_processed"] is True
        assert StripeProvider.EVENT_MAP["payment_method.detached"] == "payment_method_removed"

    async def test_automatically_updated_refreshes_expiry(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_method(fake_crud, "stripe", 42, "pm_1", exp_year=2026)
        updated = {**PM, "card": {**PM["card"], "exp_year": 2031}}
        await provider._dispatch_event({"type": "payment_method.automatically_updated", "data": {"object": updated}})
        assert fake_crud.rows("payment_methods")[0]["exp_year"] == 2031

    async def test_customer_default_is_synced(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_method(fake_crud, "stripe", 42, "pm_1")
        await method_store.save_method(fake_crud, "stripe", 42, "pm_2")
        customer = {"id": "cus_1", "invoice_settings": {"default_payment_method": "pm_2"}}
        await provider._dispatch_event({"type": "customer.updated", "data": {"object": customer}})
        assert (await method_store.default_method(fake_crud, 42))["gateway_method_id"] == "pm_2"

    async def test_customer_default_does_not_override_another_providers_default(self, fake_crud):
        """The user's Kirak default is on Square; Stripe's own customer default is
        only Stripe's, and must not take the user's default away from Square."""
        provider = _provider(fake_crud)
        await method_store.save_method(fake_crud, "square", 42, "sq_1")
        await method_store.save_method(fake_crud, "stripe", 42, "pm_1")
        customer = {"id": "cus_1", "invoice_settings": {"default_payment_method": "pm_1"}}
        result = await provider._dispatch_event({"type": "customer.updated", "data": {"object": customer}})
        assert result["success"] is True
        assert (await method_store.default_method(fake_crud, 42))["gateway_method_id"] == "sq_1"

    async def test_customer_default_is_synced_when_the_user_has_no_default(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_method(fake_crud, "stripe", 42, "pm_1")
        fake_crud.rows("payment_methods")[0]["is_default"] = False
        customer = {"id": "cus_1", "invoice_settings": {"default_payment_method": "pm_1"}}
        await provider._dispatch_event({"type": "customer.updated", "data": {"object": customer}})
        assert (await method_store.default_method(fake_crud, 42))["gateway_method_id"] == "pm_1"

    def test_capabilities(self, fake_crud):
        caps = _provider(fake_crud).capabilities
        assert "payment_methods" in caps

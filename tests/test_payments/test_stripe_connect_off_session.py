# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Stripe Connect off-session charges: destination charge with the platform fee."""
import hashlib
import hmac
import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from kirak.core.exceptions import KirakException
from kirak.core.manifest import PaymentsManifest
from kirak.payments.operations.payment_methods import _charge_off_session
from kirak.payments.payments import Payments
from kirak.payments.services.stripe_api import StripeApi
from kirak.payments.services.stripe_connect import StripeConnectProvider
from kirak.payments.utils import method_store

from .conftest import fake_stripe, stripe_refusal

METHOD = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "gateway_method_id": "pm_1", "gateway_customer_id": "cus_1"}
PARAMS = {"user_id": 42, "amount": 10000, "currency": "USD", "name": "Order", "idempotency_key": "k1",
          "initiated_by": {"role": "system", "user_id": None}, "method": METHOD, "merchant_user_id": 99}
MERCHANT = {"stripe_account_id": "acct_1", "charges_enabled": True, "platform_fee_percent": 5.0}
CONNECT_SECRET = "whsec"
CREATE = ("POST", "payment_intents")
CHECKOUT = ("POST", "checkout/sessions")
SUCCEEDED = {"id": "pi_1", "status": "succeeded"}


def signed(payload: bytes, secret: str) -> str:
    timestamp = int(time.time())
    digest = hmac.new(secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


def event_payload(event: dict, secret: str) -> dict:
    payload = json.dumps(event).encode()
    return {"payload": payload, "signature": signed(payload, secret)}


def _provider(fake_crud, merchant=MERCHANT):
    provider = StripeConnectProvider.__new__(StripeConnectProvider)
    provider.payments = SimpleNamespace(_kirak=fake_crud, logger=logging.getLogger("kirak.test"))
    provider.config = {"name": "connect"}
    provider._api_key = "sk_test_fake"
    provider._api = StripeApi("sk_test_fake", timeout=10.0)
    provider.connect_webhook_secret = CONNECT_SECRET
    provider.platform_webhook_secret = ""
    provider.success_url = "https://shop.example/payment/success"
    provider.cancel_url = "https://shop.example/payment/cancel"
    provider._resolve_merchant = AsyncMock(return_value=merchant)
    return provider


class TestConnectCharge:
    async def test_destination_charge_with_fee(self, fake_crud):
        provider = _provider(fake_crud)
        calls = fake_stripe(provider, {CREATE: SUCCEEDED})
        await provider.charge_off_session(dict(PARAMS))
        sent = calls[-1].params
        assert sent["application_fee_amount"] == 500
        assert sent["transfer_data"] == {"destination": "acct_1"}
        assert sent["off_session"] is True
        provider._resolve_merchant.assert_awaited_once_with(99, None)

    async def test_merchant_is_required(self, fake_crud):
        provider = _provider(fake_crud)
        params = dict(PARAMS)
        params.pop("merchant_user_id")
        with pytest.raises(KirakException) as ei:
            await provider.charge_off_session(params)
        assert ei.value.code == "MISSING_MERCHANT_IDENTIFIER"
        assert fake_crud.rows("transactions") == []

    async def test_inactive_merchant_is_403(self, fake_crud):
        provider = _provider(fake_crud, merchant={**MERCHANT, "charges_enabled": False})
        with pytest.raises(KirakException) as ei:
            await provider.charge_off_session(dict(PARAMS))
        assert ei.value.code == "MERCHANT_NOT_ACTIVATED"
        assert fake_crud.rows("transactions") == []

    async def test_merchant_not_connected_is_404(self, fake_crud):
        provider = _provider(fake_crud, merchant=None)
        with pytest.raises(KirakException) as ei:
            await provider.charge_off_session(dict(PARAMS))
        assert ei.value.code == "MERCHANT_NOT_CONNECTED"
        assert fake_crud.rows("transactions") == []

    async def test_missing_stripe_account_id_fails_before_pending_row(self, fake_crud):
        """A malformed merchant row (no stripe_account_id) must fail while computing
        the destination-charge fee, before charge_off_session's super() call writes
        the PENDING row."""
        provider = _provider(fake_crud, merchant={"charges_enabled": True, "platform_fee_percent": 5.0})
        with pytest.raises(KeyError):
            await provider.charge_off_session(dict(PARAMS))
        assert fake_crud.rows("transactions") == []

    async def test_connect_extra_does_not_leak(self, fake_crud):
        provider = _provider(fake_crud)
        calls = fake_stripe(provider, {CREATE: SUCCEEDED})
        await provider.charge_off_session(dict(PARAMS))
        sent = calls[-1].params
        assert "_connect_extra" not in sent
        assert "_merchant" not in sent
        assert "_connect_extra" not in sent["metadata"]
        assert "_merchant" not in sent["metadata"]
        row = fake_crud.rows("transactions")[0]
        assert "_connect_extra" not in row["payment_meta"]
        assert "_merchant" not in row["payment_meta"]

    async def test_setup_session_is_handled(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_customer(fake_crud, "connect", "42", "cus_1")
        session = {"id": "cs_1", "mode": "setup", "customer": "cus_1", "setup_intent": "seti_1",
                   "metadata": {"user_id": "42", "kirak_setup": "1"}}
        pm = {"id": "pm_1", "type": "card", "card": {"brand": "visa", "last4": "4242"}}
        fake_stripe(provider, {("GET", "setup_intents/seti_1"): {"payment_method": "pm_1"},
                               ("GET", "payment_methods/pm_1"): pm})
        result = await provider._dispatch_connect_event({"type": "checkout.session.completed", "data": {"object": session}})
        assert result["event_type"] == "payment_method.saved"
        assert StripeConnectProvider.EVENT_MAP["payment_intent.succeeded.off_session"] == "payment_completed"

    async def test_setup_session_without_kirak_flag_is_ignored(self, fake_crud):
        """A setup-mode session Kirak did not start (no kirak_setup=1 metadata) must
        not be treated as a saved-method setup."""
        provider = _provider(fake_crud)
        session = {"id": "cs_1", "mode": "setup", "customer": "cus_1", "setup_intent": "seti_1",
                   "metadata": {"user_id": "42"}}
        result = await provider._dispatch_connect_event({"type": "checkout.session.completed", "data": {"object": session}})
        assert result == {"success": True, "message": "Setup session not started by Kirak"}
        assert fake_crud.rows("payment_methods") == []

    def test_capabilities(self, fake_crud):
        caps = _provider(fake_crud).capabilities
        assert {"payment_methods", "off_session"} <= caps

    async def test_off_session_payment_intent_is_tagged_with_the_instance(self, fake_crud):
        provider = _provider(fake_crud)
        calls = fake_stripe(provider, {CREATE: SUCCEEDED})
        await provider.charge_off_session(dict(PARAMS))
        assert calls[-1].params["metadata"]["kirak_instance"] == "connect"

    async def test_setup_session_is_tagged_with_the_instance(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_customer(fake_crud, "connect", 42, "cus_1")
        calls = fake_stripe(provider, {CHECKOUT: {"id": "cs_1", "url": "u"}})
        await provider.start_payment_method_setup({"user_id": 42, "consent": {"text_version": "v1"}})
        assert calls[-1].params["metadata"]["kirak_instance"] == "connect"


class TestConnectRecoveryLink:
    async def test_requires_action_gets_a_connect_recovery_url(self, fake_crud):
        """The recovery checkout for a Connect charge needs the merchant, or
        _active_merchant rejects it and action_url is lost."""
        provider = _provider(fake_crud)
        module = Payments(kirak_instance=SimpleNamespace(
            manifest=SimpleNamespace(payments=PaymentsManifest(require_auth=True)),
        ))
        module._kirak = fake_crud
        module._get_provider = lambda name=None: provider
        await method_store.save_method(fake_crud, "connect", 42, "pm_1", gateway_customer_id="cus_1")
        auth_error = stripe_refusal(402, {"error": {"code": "authentication_required",
                                                    "payment_intent": {"id": "pi_1"}}})
        charge = {"user_id": "42", "amount": 1500, "currency": "usd", "name": "Usage", "idempotency_key": "k1",
                  "merchant_user_id": 99, "description": "Order 7"}
        calls = fake_stripe(provider, {CREATE: auth_error,
                                       CHECKOUT: {"id": "cs_2", "url": "https://pay/recover"}})
        result = await _charge_off_session(module, "payments", charge, {"role": "admin", "user_id": "1"})
        assert result["data"]["status"] == "requires_action"
        assert result["data"]["action_url"] == "https://pay/recover"
        assert provider._resolve_merchant.await_args_list[-1].args == (99, None)
        assert calls[-1].params["line_items"][0]["price_data"]["product_data"]["description"] == "Order 7"
        recovery = [r for r in fake_crud.rows("transactions") if r["id"] != result["data"]["transaction_id"]][0]
        assert recovery["payment_meta"]["recovers_transaction_id"] == result["data"]["transaction_id"]

    async def test_checkout_without_payment_meta_saves_only_its_reference(self, fake_crud):
        provider = _provider(fake_crud)
        fake_stripe(provider, {CHECKOUT: {"id": "cs_1", "url": "u"}})
        await provider.initiate_payment({
            "user_id": 42, "amount": 1000, "currency": "usd", "name": "Order", "merchant_user_id": 99,
        })
        assert list(fake_crud.rows("transactions")[0]["payment_meta"]) == ["kirak_ref"]


class TestConnectCheckoutOwnership:
    """A stripe and a stripe_connect instance on one account both receive the
    platform's checkout events; each writes only its own transactions."""

    async def test_plain_stripe_checkout_is_left_alone(self, fake_crud):
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append(
            {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "pending", "payment_service": "stripe", "transaction_id": "cs_1"}
        )
        session = {"id": "cs_1", "mode": "payment", "payment_intent": "pi_1", "payment_status": "paid",
                   "metadata": {"user_id": "42", "db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}}
        result = await provider._on_connect_checkout_completed(session)
        assert result == {"success": True, "message": "Handled by another instance", "already_processed": True}
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_plain_stripe_async_failure_is_left_alone(self, fake_crud):
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append(
            {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "pending", "payment_service": "stripe", "transaction_id": "cs_1"}
        )
        result = await provider._on_connect_checkout_async_failed({"id": "cs_1", "metadata": {"db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}})
        assert result == {"success": True, "message": "Handled by another instance", "already_processed": True}
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_own_checkout_completes(self, fake_crud):
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append(
            {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "pending", "payment_service": "connect", "transaction_id": "cs_1"}
        )
        session = {"id": "cs_1", "mode": "payment", "payment_intent": "pi_1", "payment_status": "paid",
                   "metadata": {"user_id": "42", "db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}}
        result = await provider._on_connect_checkout_completed(session)
        assert result["success"] is True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"


class TestConnectWebhookTwoSecrets:
    def _provider(self, fake_crud):
        provider = _provider(fake_crud)
        provider.connect_webhook_secret = "whsec_connect"
        provider.platform_webhook_secret = "whsec_platform"
        return provider

    async def test_platform_secret_verifies_when_connect_secret_fails(self, fake_crud):
        provider = self._provider(fake_crud)
        event = {"type": "payment_intent.succeeded", "data": {"object": {}}}
        result = await provider.handle_webhook(event_payload(event, "whsec_platform"))
        assert result["status"] == "success"
        assert result["data"]["event_type"] == "payment_intent.succeeded"

    async def test_neither_secret_verifies_is_rejected(self, fake_crud):
        provider = self._provider(fake_crud)
        event = {"type": "payment_intent.succeeded", "data": {"object": {}}}
        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(event_payload(event, "whsec_someone_else"))
        assert ei.value.code == "INVALID_WEBHOOK_SIGNATURE"

    async def test_redelivered_event_is_skipped_by_event_id(self, fake_crud):
        provider = self._provider(fake_crud)
        event = {"id": "evt_1", "type": "account.updated",
                 "data": {"object": {"id": "acct_1", "charges_enabled": True}}}
        provider._dispatch_connect_event = AsyncMock(return_value={"success": True})

        request = event_payload(event, "whsec_connect")
        first = await provider.handle_webhook(request)
        again = await provider.handle_webhook(request)

        assert "already_processed" not in first["data"]
        assert again["data"]["already_processed"] is True
        assert again["data"]["event_type"] == "account.updated"
        provider._dispatch_connect_event.assert_awaited_once()
        [row] = fake_crud.rows("webhook_events")
        assert row["event_key"] == "stripe_connect:connect:evt_1"

    async def test_failed_event_is_not_marked_processed(self, fake_crud):
        provider = self._provider(fake_crud)
        event = {"id": "evt_1", "type": "account.updated", "data": {"object": {}}}
        with pytest.raises(KirakException):
            await provider.handle_webhook(event_payload(event, "whsec_connect"))
        assert fake_crud.rows("webhook_events") == []

    async def test_no_platform_secret_configured_keeps_old_behavior(self, fake_crud):
        """Single-secret case (no platform_webhook_secret): unchanged error/code."""
        provider = _provider(fake_crud)
        event = {"id": "evt_1", "type": "account.updated", "data": {"object": {}}}
        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(event_payload(event, "whsec_someone_else"))
        assert ei.value.code == "INVALID_WEBHOOK_SIGNATURE"
        assert ei.value.status_code == 400

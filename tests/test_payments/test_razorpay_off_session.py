# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Razorpay registration links, registration-payment webhooks and recurring charges."""
import pytest

pytest.importorskip("razorpay")

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import razorpay
import requests

from kirak.payments.providers.base import FOREIGN_RESULT
from kirak.payments.services.razorpay import RazorpayProvider
from kirak.payments.utils import method_store

CONSENT = {"text_version": "v1", "agreed_at": "2026-09-23T00:00:00+00:00"}
CONSENT2 = {"text_version": "v2", "agreed_at": "2026-09-24T00:00:00+00:00"}
METHOD = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "gateway_method_id": "token_1", "gateway_customer_id": "cust_1"}
PARAMS = {"user_id": 42, "amount": 50000, "currency": "INR", "name": "Usage", "idempotency_key": "k1",
          "initiated_by": {"role": "system", "user_id": None}, "method": METHOD}


def _provider(fake_crud):
    provider = RazorpayProvider.__new__(RazorpayProvider)
    provider.payments = SimpleNamespace(_kirak=fake_crud, logger=logging.getLogger("kirak.test"))
    provider.config = {"name": "razorpay"}
    provider.client = MagicMock()
    provider.key_id = "rzp_test"
    provider.key_secret = "secret"
    provider.webhook_secret = "whsec"
    provider.success_url = "/payment/success"
    provider.cancel_url = "/payment/cancel"
    return provider


class TestSetup:
    async def test_registration_link(self, fake_crud):
        provider = _provider(fake_crud)
        provider.client.registration_link.create.return_value = {
            "id": "inv_1", "short_url": "https://rzp.io/i/x", "customer_id": "cust_1",
        }
        params = {"user_id": 42, "consent": CONSENT, "payment_email": "a@b.c", "customer_name": "A",
                  "customer_phone": "9999999999", "method": "card", "max_amount": 500000}
        result = await provider.start_payment_method_setup(params)
        data = provider.client.registration_link.create.call_args.args[0]
        assert data["customer"] == {"name": "A", "email": "a@b.c", "contact": "9999999999"}
        assert "customer_id" not in data
        assert data["subscription_registration"]["method"] == "card"
        assert data["subscription_registration"]["max_amount"] == 500000
        assert data["notes"]["user_id"] == "42"
        assert result["data"]["url"] == "https://rzp.io/i/x"
        assert result["data"]["registration_link_id"] == "inv_1"
        customer = await method_store.find_customer(fake_crud, "razorpay", 42, gateway_customer_id="cust_1")
        assert customer["gateway_customer_id"] == "cust_1"
        assert customer["meta"]["contact"] == "9999999999"
        assert customer["meta"]["registration_links"]["inv_1"]["consent"]["text_version"] == "v1"

    async def test_attach_is_not_supported(self, fake_crud):
        from kirak.core.exceptions import KirakException
        with pytest.raises(KirakException) as ei:
            await _provider(fake_crud).attach_payment_method({})
        assert ei.value.status_code == 501

    async def test_registration_link_bad_request_raises(self, fake_crud):
        from kirak.core.exceptions import KirakException
        provider = _provider(fake_crud)
        provider.client.registration_link.create.side_effect = razorpay.errors.BadRequestError("bad request")
        params = {"user_id": 42, "consent": CONSENT, "method": "card"}
        with pytest.raises(KirakException) as ei:
            await provider.start_payment_method_setup(params)
        assert ei.value.status_code == 400

    async def test_second_link_keeps_the_first_links_consent(self, fake_crud):
        provider = _provider(fake_crud)
        provider.client.registration_link.create.return_value = {
            "id": "inv_1", "short_url": "https://rzp.io/i/x", "customer_id": "cust_1",
        }
        await provider.start_payment_method_setup({"user_id": 42, "consent": CONSENT, "method": "card"})
        provider.client.registration_link.create.return_value = {
            "id": "inv_2", "short_url": "https://rzp.io/i/y", "customer_id": "cust_1",
        }
        await provider.start_payment_method_setup({"user_id": 42, "consent": CONSENT2, "method": "upi"})
        customer = await method_store.find_customer(fake_crud, "razorpay", 42, gateway_customer_id="cust_1")
        links = customer["meta"]["registration_links"]
        assert links["inv_1"]["consent"]["text_version"] == "v1"
        assert links["inv_2"]["consent"]["text_version"] == "v2"

    async def test_second_setup_with_a_new_customer_id_keeps_both(self, fake_crud):
        provider = _provider(fake_crud)
        provider.client.registration_link.create.return_value = {
            "id": "inv_1", "short_url": "https://rzp.io/i/x", "customer_id": "cust_1",
        }
        await provider.start_payment_method_setup({"user_id": 42, "consent": CONSENT, "method": "card"})
        provider.client.registration_link.create.return_value = {
            "id": "inv_2", "short_url": "https://rzp.io/i/y", "customer_id": "cust_2",
        }
        await provider.start_payment_method_setup({"user_id": 42, "consent": CONSENT2, "method": "card"})
        first = await method_store.find_customer_by_gateway_id(fake_crud, "razorpay", "cust_1")
        second = await method_store.find_customer_by_gateway_id(fake_crud, "razorpay", "cust_2")
        assert (first["user_id"], second["user_id"]) == (42, 42)
        assert list(second["meta"]["registration_links"]) == ["inv_2"]

        provider.client.token.fetch.return_value = {"id": "token_1", "method": "card", "card": {}}
        payment = {"id": "pay_1", "customer_id": "cust_2", "token_id": "token_1", "invoice_id": "inv_2"}
        result = await provider._dispatch_event({"event": "payment.captured", "payload": {"payment": {"entity": payment}}})
        assert result["event_type"] == "payment_method.saved"
        assert fake_crud.rows("payment_methods")[0]["gateway_customer_id"] == "cust_2"

    async def test_first_link_still_completes_after_a_second_customer_id(self, fake_crud):
        provider = _provider(fake_crud)
        provider.client.registration_link.create.return_value = {
            "id": "inv_1", "short_url": "https://rzp.io/i/x", "customer_id": "cust_A",
        }
        await provider.start_payment_method_setup({"user_id": 42, "consent": CONSENT, "method": "card"})
        provider.client.registration_link.create.return_value = {
            "id": "inv_2", "short_url": "https://rzp.io/i/y", "customer_id": "cust_B",
        }
        await provider.start_payment_method_setup({"user_id": 42, "consent": CONSENT2, "method": "card"})

        provider.client.token.fetch.return_value = {"id": "token_A", "method": "card", "card": {}}
        payment = {"id": "pay_1", "customer_id": "cust_A", "token_id": "token_A", "invoice_id": "inv_1"}
        result = await provider._dispatch_event({"event": "payment.captured", "payload": {"payment": {"entity": payment}}})
        assert result["event_type"] == "payment_method.saved"
        row = fake_crud.rows("payment_methods")[0]
        assert (row["user_id"], row["gateway_customer_id"], row["gateway_method_id"]) == (42, "cust_A", "token_A")
        assert row["consent"]["text_version"] == "v1"


class TestRegistrationPaymentWebhook:
    async def test_a_token_saved_for_another_user_is_left_alone(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_method(fake_crud, "razorpay", 7, "token_1", consent={"text_version": "other"})
        before = [dict(method) for method in fake_crud.rows("payment_methods")]
        provider.client.registration_link.create.return_value = {
            "id": "inv_1", "short_url": "https://rzp.io/x", "customer_id": "cust_1",
        }
        await provider.start_payment_method_setup({"user_id": 42, "consent": CONSENT, "method": "card"})
        provider.client.token.fetch.return_value = {"id": "token_1", "method": "card", "card": {}}
        payment = {"id": "pay_1", "customer_id": "cust_1", "token_id": "token_1", "invoice_id": "inv_1"}
        result = await provider._dispatch_event({"event": "payment.captured", "payload": {"payment": {"entity": payment}}})
        assert result["success"] is True and result["already_processed"] is True
        assert fake_crud.rows("payment_methods") == before

    async def test_saves_the_method(self, fake_crud):
        provider = _provider(fake_crud)
        provider.client.registration_link.create.return_value = {
            "id": "inv_1", "short_url": "https://rzp.io/x", "customer_id": "cust_1",
        }
        await provider.start_payment_method_setup({"user_id": 42, "consent": CONSENT, "method": "card"})
        provider.client.token.fetch.return_value = {
            "id": "token_1", "method": "card",
            "card": {"network": "Visa", "last4": "1111", "expiry_month": 12, "expiry_year": 2030},
        }
        payment = {"id": "pay_1", "customer_id": "cust_1", "token_id": "token_1", "invoice_id": "inv_1", "notes": []}
        result = await provider._dispatch_event({"event": "payment.captured", "payload": {"payment": {"entity": payment}}})
        provider.client.token.fetch.assert_called_once_with("cust_1", "token_1")
        assert result["event_type"] == "payment_method.saved"
        row = fake_crud.rows("payment_methods")[0]
        assert (row["gateway_method_id"], row["brand"], row["last4"], row["user_id"]) == ("token_1", "Visa", "1111", 42)
        assert row["status"] == method_store.METHOD_ACTIVE
        assert row["consent"]["text_version"] == "v1"
        assert RazorpayProvider.EVENT_MAP["payment_method.saved"] == "payment_method_saved"

    async def test_via_payment_authorized(self, fake_crud):
        provider = _provider(fake_crud)
        provider.client.registration_link.create.return_value = {
            "id": "inv_1", "short_url": "https://rzp.io/x", "customer_id": "cust_1",
        }
        await provider.start_payment_method_setup({"user_id": 42, "consent": CONSENT, "method": "card"})
        provider.client.token.fetch.return_value = {"id": "token_1", "method": "card", "card": {}}
        payment = {"id": "pay_1", "customer_id": "cust_1", "token_id": "token_1", "invoice_id": "inv_1", "notes": {}}
        result = await provider._dispatch_event({"event": "payment.authorized", "payload": {"payment": {"entity": payment}}})
        assert result["event_type"] == "payment_method.saved"
        assert fake_crud.rows("payment_methods")[0]["user_id"] == 42

    async def test_plain_payment_authorized_is_unhandled(self, fake_crud):
        provider = _provider(fake_crud)
        payment = {"id": "pay_1", "status": "authorized"}
        result = await provider._dispatch_event({"event": "payment.authorized", "payload": {"payment": {"entity": payment}}})
        assert result == {"success": True, "message": "Unhandled event: payment.authorized"}

    async def test_unknown_customer_falls_through(self, fake_crud):
        """An unknown customer_id must never fail the webhook (that causes a 500
        retry storm) -- it just has nothing to save."""
        provider = _provider(fake_crud)
        payment = {"id": "pay_1", "customer_id": "cust_x", "token_id": "token_1", "invoice_id": "inv_1"}
        result = await provider._dispatch_event({"event": "payment.captured", "payload": {"payment": {"entity": payment}}})
        assert result["success"] is True
        assert fake_crud.rows("payment_methods") == []

        result = await provider._dispatch_event({"event": "payment.authorized", "payload": {"payment": {"entity": payment}}})
        assert result["success"] is True

    async def test_known_customer_unrecognised_invoice_saves_nothing(self, fake_crud):
        provider = _provider(fake_crud)
        provider.client.registration_link.create.return_value = {
            "id": "inv_1", "short_url": "https://rzp.io/x", "customer_id": "cust_1",
        }
        await provider.start_payment_method_setup({"user_id": 42, "consent": CONSENT, "method": "card"})
        payment = {"id": "pay_1", "customer_id": "cust_1", "token_id": "token_1", "invoice_id": "inv_unrelated"}
        result = await provider._dispatch_event({"event": "payment.captured", "payload": {"payment": {"entity": payment}}})
        assert result["success"] is True
        assert fake_crud.rows("payment_methods") == []
        provider.client.token.fetch.assert_not_called()

    async def test_subscription_shaped_payment_is_ignored(self, fake_crud):
        """A Razorpay subscription's own charge also carries token_id/customer_id --
        it must not be mistaken for a registration link's authorization payment
        (that would save the subscription's token as a saved method with no consent
        of its own), and must not fail either (subscription.charged already settles
        the subscription; payment.captured seeing the same payment is not an error)."""
        provider = _provider(fake_crud)
        provider.client.registration_link.create.return_value = {
            "id": "inv_1", "short_url": "https://rzp.io/x", "customer_id": "cust_1",
        }
        await provider.start_payment_method_setup({"user_id": 42, "consent": CONSENT, "method": "card"})
        payment = {
            "id": "pay_1", "customer_id": "cust_1", "token_id": "token_1",
            "subscription_id": "sub_1", "invoice_id": "inv_1",
        }
        result = await provider._dispatch_event({"event": "payment.captured", "payload": {"payment": {"entity": payment}}})
        assert result["success"] is True
        assert fake_crud.rows("payment_methods") == []
        provider.client.token.fetch.assert_not_called()

    async def test_two_links_the_token_gets_its_own_links_consent(self, fake_crud):
        provider = _provider(fake_crud)
        provider.client.registration_link.create.return_value = {
            "id": "inv_1", "short_url": "https://rzp.io/x", "customer_id": "cust_1",
        }
        await provider.start_payment_method_setup({"user_id": 42, "consent": CONSENT, "method": "card"})
        provider.client.registration_link.create.return_value = {
            "id": "inv_2", "short_url": "https://rzp.io/y", "customer_id": "cust_1",
        }
        await provider.start_payment_method_setup({"user_id": 42, "consent": CONSENT2, "method": "card"})

        provider.client.token.fetch.return_value = {"id": "token_2", "method": "card", "card": {}}
        payment = {"id": "pay_2", "customer_id": "cust_1", "token_id": "token_2", "invoice_id": "inv_2"}
        await provider._dispatch_event({"event": "payment.captured", "payload": {"payment": {"entity": payment}}})
        row = fake_crud.rows("payment_methods")[0]
        assert row["gateway_method_id"] == "token_2"
        assert row["consent"]["text_version"] == "v2"

    @pytest.mark.parametrize("link_field", ["invoice_id", "subscription_id"])
    async def test_failed_untracked_payment_is_skipped(self, fake_crud, link_field):
        """A failed registration-link (or subscription) payment has no Kirak
        transaction; reporting a failure would make Razorpay retry forever."""
        provider = _provider(fake_crud)
        payment = {"id": "pay_1", "customer_id": "cust_1", link_field: "inv_1", "notes": []}
        result = await provider._dispatch_event({"event": "payment.failed", "payload": {"payment": {"entity": payment}}})
        assert result == FOREIGN_RESULT

    async def test_failed_bare_payment_is_acknowledged(self, fake_crud):
        """A payment Kirak did not create (a dashboard link) is not an error
        either; Razorpay disables a webhook after 24 h of failures."""
        provider = _provider(fake_crud)
        result = await provider._dispatch_event({"event": "payment.failed", "payload": {"payment": {"entity": {"notes": {}}}}})
        assert result == FOREIGN_RESULT

    async def test_token_cancelled_revokes(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_method(fake_crud, "razorpay", 42, "token_1")
        result = await provider._dispatch_event({"event": "token.cancelled", "payload": {"token": {"entity": {"id": "token_1"}}}})
        assert RazorpayProvider.EVENT_MAP["token.cancelled"] == "payment_method_removed"
        assert "already_processed" not in result
        assert fake_crud.rows("payment_methods")[0]["status"] == "revoked"


class TestMandateConfirmation:
    """E-mandate/NACH/UPI tokens need a separate bank confirmation -- unlike card,
    their token entity carries a recurring_details.status lifecycle field."""

    async def test_unconfirmed_mandate_is_saved_pending(self, fake_crud):
        provider = _provider(fake_crud)
        provider.client.registration_link.create.return_value = {
            "id": "inv_1", "short_url": "https://rzp.io/x", "customer_id": "cust_1",
        }
        await provider.start_payment_method_setup({"user_id": 42, "consent": CONSENT, "method": "emandate"})
        provider.client.token.fetch.return_value = {
            "id": "token_1", "method": "emandate", "recurring_details": {"status": "initiated"},
        }
        payment = {"id": "pay_1", "customer_id": "cust_1", "token_id": "token_1", "invoice_id": "inv_1"}
        result = await provider._dispatch_event({"event": "payment.captured", "payload": {"payment": {"entity": payment}}})
        assert result.get("event_type") != "payment_method.saved"
        row = fake_crud.rows("payment_methods")[0]
        assert row["status"] == method_store.METHOD_PENDING
        assert row["is_default"] is False
        assert await method_store.default_method(fake_crud, 42) is None
        assert await method_store.list_methods(fake_crud, 42) == []

    async def test_token_confirmed_activates_and_reports_the_event(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_method(fake_crud, "razorpay", 42, "token_1", status=method_store.METHOD_PENDING)
        result = await provider._dispatch_event({"event": "token.confirmed", "payload": {"token": {"entity": {"id": "token_1"}}}})
        assert result["event_type"] == "payment_method.saved"
        row = fake_crud.rows("payment_methods")[0]
        assert row["status"] == method_store.METHOD_ACTIVE
        assert row["is_default"] is True

    async def test_token_confirmed_for_unknown_token_is_already_processed(self, fake_crud):
        provider = _provider(fake_crud)
        result = await provider._dispatch_event({"event": "token.confirmed", "payload": {"token": {"entity": {"id": "token_x"}}}})
        assert result["success"] is True
        assert result["already_processed"] is True

    async def test_token_rejected_revokes_the_pending_token(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_method(fake_crud, "razorpay", 42, "token_1", status=method_store.METHOD_PENDING)
        result = await provider._dispatch_event({"event": "token.rejected", "payload": {"token": {"entity": {"id": "token_1"}}}})
        assert result["success"] is True
        assert "event_type" not in result
        assert fake_crud.rows("payment_methods")[0]["status"] == method_store.METHOD_REVOKED


class TestCharge:
    async def test_order_then_recurring_payment(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_customer(fake_crud, "razorpay", 42, "cust_1", "a@b.c", meta={"contact": "9999999999"})
        provider.client.order.create.return_value = {"id": "order_1"}
        provider.client.payment.createRecurring.return_value = {"razorpay_payment_id": "pay_1", "razorpay_order_id": "order_1"}
        result = await provider.charge_off_session(dict(PARAMS))
        order = provider.client.order.create.call_args.args[0]
        tid = result["data"]["transaction_id"]
        assert order["amount"] == 50000 and order["currency"] == "INR"
        assert order["notes"]["db_transaction_id"] == str(tid)
        payment = provider.client.payment.createRecurring.call_args.args[0]
        assert (payment["token"], payment["customer_id"], payment["order_id"]) == ("token_1", "cust_1", "order_1")
        assert (payment["email"], payment["contact"]) == ("a@b.c", "9999999999")
        assert payment["notes"]["db_transaction_id"] == str(tid)
        assert result["data"] == {"transaction_id": tid, "status": "processing", "gateway_payment_id": "pay_1"}

    async def test_captured_webhook_with_db_transaction_id_completes_it(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_customer(fake_crud, "razorpay", 42, "cust_1", "a@b.c", meta={"contact": "1"})
        provider.client.order.create.return_value = {"id": "order_1"}
        provider.client.payment.createRecurring.return_value = {"razorpay_payment_id": "pay_1"}
        await provider.charge_off_session(dict(PARAMS))
        # Razorpay echoes the notes the payment was created with.
        notes = provider.client.payment.createRecurring.call_args.args[0]["notes"]
        payment = {
            "id": "pay_1", "status": "captured", "notes": notes, "email": "a@b.c",
            "customer_id": "cust_1", "token_id": "token_1",
        }
        result = await provider._dispatch_event({"event": "payment.captured", "payload": {"payment": {"entity": payment}}})
        assert "already_processed" not in result
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_create_recurring_server_error_leaves_processing(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_customer(fake_crud, "razorpay", 42, "cust_1", "a@b.c", meta={"contact": "1"})
        provider.client.order.create.return_value = {"id": "order_1"}
        provider.client.payment.createRecurring.side_effect = razorpay.errors.ServerError("gateway timeout")
        result = await provider.charge_off_session(dict(PARAMS))
        assert result["data"]["status"] == "processing"
        assert result["data"]["gateway_payment_id"] is None
        row = fake_crud.rows("transactions")[0]
        assert row["payment_status"] == "processing"
        assert row["ipn_dump"]["outcome"] == "unknown"
        assert row["ipn_dump"]["order_id"] == "order_1"

    async def test_create_recurring_connection_error_leaves_processing(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_customer(fake_crud, "razorpay", 42, "cust_1", "a@b.c", meta={"contact": "1"})
        provider.client.order.create.return_value = {"id": "order_1"}
        provider.client.payment.createRecurring.side_effect = requests.exceptions.ConnectionError("no route")
        result = await provider.charge_off_session(dict(PARAMS))
        assert result["data"]["status"] == "processing"
        row = fake_crud.rows("transactions")[0]
        assert row["payment_status"] == "processing"

    async def test_create_recurring_gateway_error_leaves_processing(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_customer(fake_crud, "razorpay", 42, "cust_1", "a@b.c", meta={"contact": "1"})
        provider.client.order.create.return_value = {"id": "order_1"}
        provider.client.payment.createRecurring.side_effect = razorpay.errors.GatewayError("bank unavailable")
        result = await provider.charge_off_session(dict(PARAMS))
        assert result["data"]["status"] == "processing"
        row = fake_crud.rows("transactions")[0]
        assert row["payment_status"] == "processing"
        assert row["ipn_dump"]["outcome"] == "unknown"

    async def test_create_recurring_bad_request_returns_failed(self, fake_crud):
        """A declined recurring payment is a result, like the other providers'
        declines -- not an error the caller has to tell apart from a bad request."""
        provider = _provider(fake_crud)
        await method_store.save_customer(fake_crud, "razorpay", 42, "cust_1", "a@b.c", meta={"contact": "1"})
        provider.client.order.create.return_value = {"id": "order_1"}
        provider.client.payment.createRecurring.side_effect = razorpay.errors.BadRequestError("card declined")
        result = await provider.charge_off_session(dict(PARAMS))
        row = fake_crud.rows("transactions")[0]
        assert result["data"] == {
            "transaction_id": row["id"], "status": "failed", "gateway_payment_id": None,
            "decline_code": "BAD_REQUEST_ERROR",
        }
        assert row["payment_status"] == "failed"
        assert row["ipn_dump"] == {"error_code": "BAD_REQUEST_ERROR", "error_description": "card declined"}
        assert "decline_code" not in row["ipn_dump"]

    async def test_charge_uses_the_methods_own_customer_contact(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_customer(
            fake_crud, "razorpay", 42, "cust_1", "old@b.c", meta={"contact": "111"}, per_gateway_customer=True,
        )
        await method_store.save_customer(
            fake_crud, "razorpay", 42, "cust_2", "new@b.c", meta={"contact": "222"}, per_gateway_customer=True,
        )
        provider.client.order.create.return_value = {"id": "order_1"}
        provider.client.payment.createRecurring.return_value = {"razorpay_payment_id": "pay_1"}
        await provider.charge_off_session(dict(PARAMS))
        payment = provider.client.payment.createRecurring.call_args.args[0]
        assert (payment["customer_id"], payment["email"], payment["contact"]) == ("cust_1", "old@b.c", "111")

    async def test_order_create_bad_request_fails(self, fake_crud):
        from kirak.core.exceptions import KirakException
        provider = _provider(fake_crud)
        await method_store.save_customer(fake_crud, "razorpay", 42, "cust_1", "a@b.c", meta={"contact": "1"})
        provider.client.order.create.side_effect = razorpay.errors.BadRequestError("bad order")
        with pytest.raises(KirakException):
            await provider.charge_off_session(dict(PARAMS))
        row = fake_crud.rows("transactions")[0]
        assert row["payment_status"] == "failed"

    async def test_detach_deletes_the_token(self, fake_crud):
        provider = _provider(fake_crud)
        await provider.detach_payment_method({"method": METHOD})
        provider.client.token.delete.assert_called_once_with("cust_1", "token_1")


class TestTwoDatabasesOnOneAccount:
    """Another Kirak database on the same Razorpay account gets the same webhooks, and
    its notes name its own, equally numbered, rows; only kirak_ref tells them apart."""

    async def _link(self, provider):
        provider.client.payment_link.create.return_value = {"id": "plink_1", "short_url": "https://rzp.io/l/x"}
        await provider.initiate_payment({"user_id": 42, "amount": 50000, "currency": "INR", "name": "Pro", "type": "one_time"})
        return provider.client.payment_link.create.call_args.args[0]["notes"]

    async def test_the_link_carries_the_rows_random_reference(self, fake_crud):
        notes = await self._link(_provider(fake_crud))
        assert notes["kirak_ref"].startswith("kirak-")
        assert fake_crud.rows("transactions")[0]["payment_meta"]["kirak_ref"] == notes["kirak_ref"]

    async def test_a_payment_of_another_database_is_left_alone(self, fake_crud):
        provider = _provider(fake_crud)
        notes = await self._link(provider)
        other = {"id": "pay_other", "notes": {**notes, "kirak_ref": "kirak-" + "0" * 32}, "email": "a@b.c"}

        captured = await provider._on_payment_captured(other)
        failed = await provider._on_payment_failed(other)

        assert captured["already_processed"] is True and failed["already_processed"] is True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"
        own = await provider._on_payment_captured({"id": "pay_1", "notes": notes, "email": "a@b.c"})
        assert own["success"] is True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_notes_without_a_reference_match_a_row_from_before_references(self, fake_crud):
        """A link made before references existed: neither side holds one."""
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", "user_id": 42, "payment_status": "pending", "payment_service": "razorpay",
            "amount": 50000, "quantity": 1, "payment_meta": {},
        })
        await provider._on_payment_captured({"id": "pay_1", "notes": {"db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005"}, "email": "a@b.c"})
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_notes_without_a_reference_never_match_a_row_that_has_one(self, fake_crud):
        """Another database on older code sends no reference; ours always does, so a
        row holding one is not that payment's."""
        provider = _provider(fake_crud)
        notes = await self._link(provider)
        legacy = {"id": "pay_old", "notes": {"db_transaction_id": notes["db_transaction_id"]}, "email": "a@b.c"}
        await provider._on_payment_captured(legacy)
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_an_off_session_charge_carries_the_reference(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_customer(fake_crud, "razorpay", 42, "cust_1", "a@b.c", meta={"contact": "1"})
        provider.client.order.create.return_value = {"id": "order_1"}
        provider.client.payment.createRecurring.return_value = {"razorpay_payment_id": "pay_1"}
        await provider.charge_off_session(dict(PARAMS))
        ref = fake_crud.rows("transactions")[0]["payment_meta"]["kirak_ref"]
        assert provider.client.order.create.call_args.args[0]["notes"]["kirak_ref"] == ref
        assert provider.client.payment.createRecurring.call_args.args[0]["notes"]["kirak_ref"] == ref

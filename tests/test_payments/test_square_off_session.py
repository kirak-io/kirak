# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Square saved cards and charge_off_session."""
import pytest

pytest.importorskip("square")

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
from square.core.api_error import ApiError

from kirak.payments.services.square import SquareProvider
from kirak.payments.utils import method_store

_short = SquareProvider._short_id

CONSENT = {"text_version": "v1", "agreed_at": "2026-09-23T00:00:00+00:00"}
METHOD = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "gateway_method_id": "ccof:1", "gateway_customer_id": "C1"}
PARAMS = {"user_id": 42, "amount": 1500, "currency": "GBP", "name": "Usage", "idempotency_key": "k1",
          "initiated_by": {"role": "system", "user_id": None}, "method": METHOD}


def _card(card_id="ccof:1"):
    return SimpleNamespace(id=card_id, card_brand="VISA", last4="1111", exp_month=1, exp_year=2031)


def _provider(fake_crud):
    provider = SquareProvider.__new__(SquareProvider)
    provider.payments = SimpleNamespace(_kirak=fake_crud, logger=logging.getLogger("kirak.test"))
    provider.config = {"name": "square"}
    provider.client = MagicMock()
    provider.location_id = "L1"
    provider.webhook_signature_key = "key"
    provider.webhook_notification_url = "https://example.com/payments/webhook/square"
    provider.success_url = "/payment/success"
    provider.cancel_url = "/payment/cancel"
    return provider


def _api_error(code):
    error = ApiError(status_code=402, body={"errors": [{"code": code, "category": "PAYMENT_METHOD_ERROR"}]})
    return error


class TestAttach:
    async def test_attach_creates_customer_and_card(self, fake_crud):
        provider = _provider(fake_crud)
        provider.client.customers.create.return_value = SimpleNamespace(customer=SimpleNamespace(id="C1"), errors=None)
        provider.client.cards.create.return_value = SimpleNamespace(card=_card(), errors=None)
        result = await provider.attach_payment_method({"user_id": 42, "payment_method_token": "cnon:1", "consent": CONSENT})
        kwargs = provider.client.cards.create.call_args.kwargs
        assert kwargs["source_id"] == "cnon:1"
        assert kwargs["card"]["customer_id"] == "C1"
        row = fake_crud.rows("payment_methods")[0]
        assert (row["gateway_method_id"], row["brand"], row["last4"]) == ("ccof:1", "VISA", "1111")
        assert result["data"]["payment_method_id"] == row["id"]

    async def test_customer_is_reused(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_customer(fake_crud, "square", 42, "C1")
        provider.client.cards.create.return_value = SimpleNamespace(card=_card(), errors=None)
        await provider.attach_payment_method({"user_id": 42, "payment_method_token": "cnon:1", "consent": CONSENT})
        provider.client.customers.create.assert_not_called()

    async def test_setup_is_not_supported(self, fake_crud):
        from kirak.core.exceptions import KirakException
        with pytest.raises(KirakException) as ei:
            await _provider(fake_crud).start_payment_method_setup({})
        assert ei.value.status_code == 501


class TestCharge:
    async def test_charges_the_card_on_file(self, fake_crud):
        provider = _provider(fake_crud)
        payment = SimpleNamespace(id="P1", status="COMPLETED", order_id="O1")
        provider.client.payments.create.return_value = SimpleNamespace(payment=payment, errors=None)
        result = await provider.charge_off_session(dict(PARAMS))
        kwargs = provider.client.payments.create.call_args.kwargs
        assert (kwargs["source_id"], kwargs["customer_id"]) == ("ccof:1", "C1")
        assert kwargs["amount_money"] == {"amount": 1500, "currency": "GBP"}
        suffix = fake_crud.rows("transactions")[0]["payment_meta"]["kirak_ref"]
        assert kwargs["idempotency_key"] == provider._gateway_idempotency_key("off_session", suffix, PARAMS)
        assert kwargs["reference_id"] == f"kirak-{_short(result['data']['transaction_id'])}-{suffix}"
        assert len(suffix) == 7 and len(kwargs["reference_id"]) == 40
        assert result["data"]["status"] == "completed"
        row = fake_crud.rows("transactions")[0]
        assert (row["payment_status"], row["transaction_id"]) == ("processing", "O1")

    async def test_decline(self, fake_crud):
        provider = _provider(fake_crud)
        provider.client.payments.create.side_effect = _api_error("INSUFFICIENT_FUNDS")
        result = await provider.charge_off_session(dict(PARAMS))
        assert result["data"]["status"] == "failed"
        assert result["data"]["decline_code"] == "INSUFFICIENT_FUNDS"

    async def test_verification_required_is_requires_action(self, fake_crud):
        provider = _provider(fake_crud)
        provider.client.payments.create.side_effect = _api_error("CARD_DECLINED_VERIFICATION_REQUIRED")
        result = await provider.charge_off_session(dict(PARAMS))
        assert result["data"]["status"] == "requires_action"

    async def test_server_error_leaves_processing(self, fake_crud):
        """A Square 5xx response means the outcome is unknown -- the payment may still
        have gone through -- so the row must not be marked FAILED (that would invite a
        double-charge on retry)."""
        provider = _provider(fake_crud)
        provider.client.payments.create.side_effect = ApiError(status_code=500, body={"errors": [{"code": "INTERNAL_SERVER_ERROR"}]})
        result = await provider.charge_off_session(dict(PARAMS))
        assert result["data"]["status"] == "processing"
        row = fake_crud.rows("transactions")[0]
        assert row["payment_status"] == "processing"
        assert row["ipn_dump"]["outcome"] == "unknown"

    async def test_connection_error_leaves_processing(self, fake_crud):
        """A network/connection failure also leaves the outcome unknown."""
        provider = _provider(fake_crud)
        provider.client.payments.create.side_effect = httpx.ConnectError("connection refused")
        result = await provider.charge_off_session(dict(PARAMS))
        assert result["data"]["status"] == "processing"
        row = fake_crud.rows("transactions")[0]
        assert row["payment_status"] == "processing"
        assert row["ipn_dump"]["outcome"] == "unknown"

    async def test_payment_webhook_completes_an_off_session_row(self, fake_crud):
        provider = _provider(fake_crud)
        provider.client.payments.create.return_value = SimpleNamespace(
            payment=SimpleNamespace(id="P1", status="COMPLETED", order_id="O1"), errors=None)
        charged = await provider.charge_off_session(dict(PARAMS))
        payment = {"id": "P1", "status": "COMPLETED", "order_id": "O1", "amount_money": {"amount": 1500}}
        result = await provider._on_payment_updated(payment)
        assert result["transaction_id"] == charged["data"]["transaction_id"]
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_payment_without_order_falls_back_to_reference_id(self, fake_crud):
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", "user_id": 42, "payment_status": "processing", "transaction_id": "P9",
            "payment_service": "square",
        })
        payment = {"id": "P9", "status": "COMPLETED", "reference_id": f"kirak-{_short('0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005')}", "amount_money": {"amount": 1}}
        result = await provider._on_payment_updated(payment)
        assert result["transaction_id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005"

    async def test_failed_payment_created_does_not_undo_a_decline(self, fake_crud):
        """A charge_off_session decline already marked the row FAILED; a later
        payment.created for the same (failed-to-create) payment must not move it back
        to PROCESSING."""
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0009", "user_id": 42, "payment_status": "failed", "transaction_id": None,
            "payment_service": "square",
        })
        payment = {"id": "P1", "status": "FAILED", "reference_id": f"kirak-{_short('0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0009')}", "amount_money": {"amount": 1500}}
        result = await provider._on_payment_created(payment)
        assert result["success"] is True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "failed"

    @pytest.mark.parametrize("handler", ["_on_payment_updated", "_on_payment_created"])
    async def test_failed_payment_event_keeps_requires_action(self, fake_crud, handler):
        """The charge asked the customer to verify; Square's FAILED payment event for
        that attempt must not turn the recoverable REQUIRES_ACTION into a hard
        decline or report payment_failed."""
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0009", "user_id": 42, "payment_status": "requires_action", "transaction_id": None,
            "payment_service": "square",
        })
        payment = {"id": "P1", "status": "FAILED", "reference_id": f"kirak-{_short('0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0009')}", "amount_money": {"amount": 1500}}
        result = await getattr(provider, handler)(payment)
        assert result == {"success": True, "message": "Kept REQUIRES_ACTION", "already_processed": True}
        assert fake_crud.rows("transactions")[0]["payment_status"] == "requires_action"

    async def test_failed_payment_event_still_fails_a_processing_row(self, fake_crud):
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0009", "user_id": 42, "payment_status": "processing", "transaction_id": None,
            "payment_service": "square",
        })
        payment = {"id": "P1", "status": "FAILED", "reference_id": f"kirak-{_short('0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0009')}", "amount_money": {"amount": 1500}}
        result = await provider._on_payment_updated(payment)
        assert "already_processed" not in result
        assert fake_crud.rows("transactions")[0]["payment_status"] == "failed"

    async def test_completed_payment_event_completes_a_requires_action_row(self, fake_crud):
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0009", "user_id": 42, "payment_status": "requires_action", "transaction_id": None,
            "payment_service": "square",
        })
        payment = {"id": "P1", "status": "COMPLETED", "reference_id": f"kirak-{_short('0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0009')}", "amount_money": {"amount": 1500}}
        await provider._on_payment_updated(payment)
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"


class TestReferenceIdMatching:
    async def test_digit_only_reference_id_does_not_match(self, fake_crud):
        """A reference_id with no kirak- prefix could be unrelated Square traffic
        (POS, invoices) on the same seller account; it must never be trusted."""
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", "user_id": 42, "payment_status": "processing", "transaction_id": "P9",
            "payment_service": "square",
        })
        payment = {"id": "P9", "status": "COMPLETED", "reference_id": "5", "amount_money": {"amount": 1}}
        result = await provider._on_payment_updated(payment)
        assert result["already_processed"] is True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "processing"

    async def test_reference_id_for_another_service_does_not_match(self, fake_crud):
        """A kirak-<id> reference_id whose row belongs to a different provider
        instance must not be completed by this one."""
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", "user_id": 42, "payment_status": "processing", "transaction_id": "P9",
            "payment_service": "stripe",
        })
        payment = {"id": "P9", "status": "COMPLETED", "reference_id": f"kirak-{_short('0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005')}", "amount_money": {"amount": 1}}
        result = await provider._on_payment_updated(payment)
        assert result["already_processed"] is True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "processing"

    async def test_reference_id_of_another_database_does_not_match(self, fake_crud):
        """Other traffic on the same seller account can name our row 5 in a reference_id;
        only the random part of the reference proves Kirak sent it."""
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", "user_id": 42, "payment_status": "processing", "payment_service": "square",
            "payment_meta": {"kirak_ref": "a1b2c3d"},
        })
        other = {"id": "P8", "status": "COMPLETED", "reference_id": f"kirak-{_short('0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005')}-fffffff", "amount_money": {"amount": 1}}
        ignored = await provider._on_payment_updated(other)
        assert ignored["already_processed"] is True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "processing"

        old_style = {**other, "id": "P7", "reference_id": f"kirak-{_short('0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005')}"}
        assert (await provider._on_payment_updated(old_style))["already_processed"] is True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "processing"

        own = {**other, "id": "P9", "reference_id": f"kirak-{_short('0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005')}-a1b2c3d"}
        await provider._on_payment_updated(own)
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"


class TestCardWebhooks:
    async def test_card_disabled_revokes(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_method(fake_crud, "square", 42, "ccof:1")
        event = {"type": "card.disabled", "data": {"object": {"card": {"id": "ccof:1"}}}}
        result = await provider._dispatch_event(event)
        assert result["user_id"] == 42
        assert SquareProvider.EVENT_MAP["card.disabled"] == "payment_method_removed"
        assert fake_crud.rows("payment_methods")[0]["status"] == "revoked"

    async def test_card_automatically_updated_refreshes(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_method(fake_crud, "square", 42, "ccof:1", exp_year=2026)
        card = {"id": "ccof:1", "card_brand": "VISA", "last_4": "1111", "exp_month": 1, "exp_year": 2032}
        await provider._dispatch_event({"type": "card.automatically_updated", "data": {"object": {"card": card}}})
        assert fake_crud.rows("payment_methods")[0]["exp_year"] == 2032


class TestSaveWhilePaying:
    async def test_completed_payment_with_flag_saves_the_card(self, fake_crud):
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "pending", "transaction_id": "O1", "payment_service": "square",
            "payment_meta": {"save_payment_method": True, "consent": CONSENT},
        })
        provider.client.customers.create.return_value = SimpleNamespace(customer=SimpleNamespace(id="C1"), errors=None)
        provider.client.cards.create.return_value = SimpleNamespace(card=_card(), errors=None)
        payment = {"id": "P1", "status": "COMPLETED", "order_id": "O1", "amount_money": {"amount": 1000}}
        await provider._on_payment_updated(payment)
        assert provider.client.cards.create.call_args.kwargs["source_id"] == "P1"
        assert provider.client.cards.create.call_args.kwargs["idempotency_key"] == "kirak-card-P1"
        assert fake_crud.rows("payment_methods")[0]["gateway_method_id"] == "ccof:1"

    async def test_card_save_4xx_does_not_block_completion(self, fake_crud):
        """The card cannot be stored (wallet payment, payment too old, etc) -- a
        definite failure -- but the payment itself succeeded and must still complete."""
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "pending", "transaction_id": "O1", "payment_service": "square",
            "payment_meta": {"save_payment_method": True, "consent": CONSENT},
        })
        provider.client.customers.create.return_value = SimpleNamespace(customer=SimpleNamespace(id="C1"), errors=None)
        provider.client.cards.create.side_effect = _api_error("INVALID_CARD_DATA")
        payment = {"id": "P1", "status": "COMPLETED", "order_id": "O1", "amount_money": {"amount": 1000}}
        result = await provider._on_payment_updated(payment)
        assert result["success"] is True
        row = fake_crud.rows("transactions")[0]
        assert row["payment_status"] == "completed"
        assert row["ipn_dump"]["card_save_error"] == "INVALID_CARD_DATA"

    async def test_card_save_5xx_leaves_row_unclaimed(self, fake_crud):
        """An ambiguous failure while saving the card must not complete the row --
        that would mean the delivery is never retried and the card never saved."""
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "pending", "transaction_id": "O1", "payment_service": "square",
            "payment_meta": {"save_payment_method": True, "consent": CONSENT},
        })
        provider.client.customers.create.return_value = SimpleNamespace(customer=SimpleNamespace(id="C1"), errors=None)
        provider.client.cards.create.side_effect = ApiError(status_code=500, body={"errors": [{"code": "INTERNAL_SERVER_ERROR"}]})
        payment = {"id": "P1", "status": "COMPLETED", "order_id": "O1", "amount_money": {"amount": 1000}}
        result = await provider._on_payment_updated(payment)
        assert result["success"] is False
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_settled_row_does_not_resave_the_card(self, fake_crud):
        """A later payment.updated for an already-COMPLETED row (e.g. a refund status
        change) must not re-run the card save -- it could reactivate a detached card,
        or fail forever on a payment now too old to store."""
        provider = _provider(fake_crud)
        fake_crud.rows("transactions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 42, "payment_status": "completed", "transaction_id": "O1",
            "payment_meta": {"save_payment_method": True, "consent": CONSENT},
        })
        payment = {"id": "P1", "status": "COMPLETED", "order_id": "O1", "amount_money": {"amount": 1000}}
        await provider._on_payment_updated(payment)
        provider.client.cards.create.assert_not_called()


class TestSubscriptionSavePaymentMethod:
    async def test_subscription_with_save_payment_method_is_not_supported(self, fake_crud):
        from kirak.core.exceptions import KirakException
        provider = _provider(fake_crud)
        with pytest.raises(KirakException) as ei:
            await provider.initiate_payment({
                "user_id": 42, "type": "subscription", "save_payment_method": True,
                "subscription_plan_variation_id": "plan_1",
            })
        assert ei.value.status_code == 501

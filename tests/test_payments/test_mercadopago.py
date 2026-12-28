# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Mercado Pago provider: config, webhook signature, Checkout Pro payments, refunds,
subscriptions (preapprovals) and read-only disputes.

Only the _mercadopago_http seam is mocked. Fixture fixtures/mercadopago/
payment_notification.json is the notification example of
https://www.mercadopago.com.br/developers/en/docs/your-integrations/notifications/webhooks
(fetched 2026-09-25), with its x-request-id; x-signature is computed here with SECRET.
"""
import hashlib
import hmac
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.payments.providers.registry import create_payments_registry
from kirak.payments.services.mercadopago import MercadoPagoProvider
from kirak.core.http import GatewayUnavailable
from tests.test_payments.conftest import fake_http

TOKEN = "TEST-1234"
SECRET = "kirak-fixture-webhook-secret"
TS = "1704908010"
REQUEST_ID = "bb56a2f1-6aae-46ac-982e-9dcd3581d08e"
SUCCESS_URL = "https://shop.example/paid"


def _provider(fake_crud=None, **overrides):
    config = {"name": "main", "access_token": TOKEN, "webhook_secret": SECRET, "success_url": SUCCESS_URL, **overrides}
    payments = SimpleNamespace(_kirak=fake_crud, logger=MagicMock()) if fake_crud is not None else None
    return MercadoPagoProvider(config=config, payments=payments)


def _gateway(provider, responses):
    provider.calls = fake_http(provider, "_mercadopago_http", responses)
    return provider


def _signature(data_id, ts=TS, request_id=REQUEST_ID, secret=SECRET):
    manifest = ""
    if data_id:
        manifest += f"id:{str(data_id).lower()};"
    if request_id:
        manifest += f"request-id:{request_id};"
    manifest += f"ts:{ts};"
    return f"ts={ts},v1=" + hmac.new(secret.encode(), manifest.encode(), hashlib.sha256).hexdigest()


def _notification(kind, object_id, action="updated", signature=None):
    body = json.dumps({"id": 1, "type": kind, "action": action, "data": {"id": str(object_id)}}).encode()
    return {
        "service": "main", "payload": body, "query": {"data.id": str(object_id), "type": kind},
        "headers": {"x-signature": signature or _signature(object_id), "x-request-id": REQUEST_ID},
    }


def _row(fake_crud, **overrides):
    row = {
        "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "transaction_id": "kirak-ref", "payment_service": "main", "payment_status": "pending",
        "user_id": "42", "amount": 10000, "quantity": 1, "currency": "BRL", "transaction_type": "one_time",
        "ipn_dump": {}, "payment_email": "buyer@example.com", **overrides,
    }
    fake_crud.rows("transactions").append(row)
    return row


def _payment(**overrides):
    return {
        "id": 999999999, "status": "approved", "status_detail": "accredited", "external_reference": "kirak-ref",
        "currency_id": "BRL", "transaction_amount": 100.0, "metadata": {"kirak_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "kirak_instance": "main"},
        "refunds": [], **overrides,
    }


def _event(result):
    from kirak.payments.operations.webhook import neutral_event

    if result["data"].get("already_processed"):
        return None
    return neutral_event(MercadoPagoProvider.EVENT_MAP.get(result["data"]["event_type"]))


class TestConfig:
    def test_type_resolves(self):
        assert create_payments_registry().resolve("mercadopago") is MercadoPagoProvider

    def test_defaults_and_secrets(self):
        provider = _provider()
        assert provider.environment == "sandbox"
        assert provider.base_url == "https://api.mercadopago.com"
        assert MercadoPagoProvider.SECRET_FIELDS == ("access_token", "webhook_secret")
        assert MercadoPagoProvider.MAJOR_UNITS is True
        assert MercadoPagoProvider.CURRENCY_EXPONENTS == {"COP": 0}

    def test_unknown_environment_fails_early(self):
        with pytest.raises(ConfigurationError):
            _provider(environment="live")

    @pytest.mark.parametrize("field", ["access_token", "webhook_secret"])
    def test_secrets_are_required(self, field):
        with pytest.raises(ConfigurationError):
            _provider(**{field: ""})

    def test_capabilities(self):
        assert _provider().capabilities == frozenset({
            "subscriptions", "subscription_lifecycle", "subscription_cancel", "subscription_update", "pause",
            "dispute_read",
        })


class TestSignature:
    async def test_the_documented_example_verifies(self, fake_crud, payment_fixture):
        fixture = payment_fixture("mercadopago", "payment_notification")
        provider = _gateway(_provider(fake_crud), {("GET", "/v1/payments/999999999"): None})
        headers = {**fixture["headers"], "x-signature": _signature("999999999")}

        with pytest.raises(KirakException) as exc:
            # Verified, then the payment is not found yet: a 500 so Mercado Pago retries.
            await provider.handle_webhook({
                "payload": fixture["body"].encode(), "query": fixture["query"], "headers": headers,
            })

        assert exc.value.code == "WEBHOOK_EVENT_PROCESSING_FAILED"
        assert fake_crud.rows("webhook_events") == []

    @pytest.mark.parametrize("signature", [
        _signature("1", secret="other"), "ts=1,v1=abc", "v1=abc", "garbage", "ts=" + TS + ",v1=" + chr(233) * 64,
    ])
    async def test_a_bad_signature_is_400(self, fake_crud, signature):
        provider = _gateway(_provider(fake_crud), {})

        with pytest.raises(KirakException) as exc:
            await provider.handle_webhook(_notification("payment", 1, signature=signature))

        assert (exc.value.code, exc.value.status_code) == ("INVALID_WEBHOOK_SIGNATURE", 400)
        assert provider.calls == []

    async def test_a_missing_signature_is_400(self, fake_crud):
        params = _notification("payment", 1)
        params["headers"].pop("x-signature")
        with pytest.raises(KirakException) as exc:
            await _provider(fake_crud).handle_webhook(params)
        assert exc.value.code == "MISSING_WEBHOOK_SIGNATURE"

    async def test_the_signed_id_is_lower_cased(self, fake_crud):
        provider = _gateway(_provider(fake_crud), {})
        body = json.dumps({"type": "unknown", "data": {"id": "ABC1"}}).encode()
        result = await provider.handle_webhook({
            "payload": body, "query": {"data.id": "ABC1"},
            "headers": {"x-signature": _signature("abc1"), "x-request-id": REQUEST_ID},
        })
        assert result["data"]["event_type"] == "unknown"

    async def test_a_body_naming_another_object_is_rejected(self, fake_crud):
        params = _notification("payment", 1)
        params["payload"] = json.dumps({"type": "payment", "data": {"id": "2"}}).encode()
        with pytest.raises(KirakException) as exc:
            await _gateway(_provider(fake_crud), {}).handle_webhook(params)
        assert exc.value.code == "INVALID_WEBHOOK_SIGNATURE"

    async def test_a_body_id_without_a_signed_query_id_is_rejected(self, fake_crud):
        params = _notification("payment", 1, signature=_signature(None))
        params["query"] = {}
        with pytest.raises(KirakException) as exc:
            await _gateway(_provider(fake_crud), {}).handle_webhook(params)
        assert exc.value.code == "INVALID_WEBHOOK_SIGNATURE"

    async def test_a_repeat_is_deduplicated(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {("GET", "/v1/payments/999999999"): _payment()})
        params = _notification("payment", 999999999)

        await provider.handle_webhook(params)
        again = await provider.handle_webhook(params)

        assert again["data"]["already_processed"] is True
        assert len(provider.calls) == 1


class TestCheckout:
    async def test_initiate_stores_the_reference_first_and_returns_the_sandbox_link(self, fake_crud):
        provider = _gateway(_provider(fake_crud), {("POST", "/checkout/preferences"): {
            "id": "pref", "init_point": "https://mp/live", "sandbox_init_point": "https://mp/sandbox",
        }})

        result = await provider.initiate_payment({
            "user_id": "42", "amount": 1050, "quantity": 2, "currency": "brl", "name": "Pro", "type": "one_time",
            "payment_email": "buyer@example.com",
        })

        [row] = fake_crud.rows("transactions")
        call = provider.calls[0]
        body = call.json
        assert row["transaction_id"].startswith("kirak-") and len(row["transaction_id"]) == 38
        assert body["external_reference"] == row["transaction_id"]
        assert body["items"] == [{"title": "Pro", "quantity": 2, "unit_price": 10.5, "currency_id": "BRL"}]
        assert body["metadata"] == {"kirak_transaction_id": str(row["id"]), "kirak_instance": "main"}
        assert body["back_urls"]["success"] == SUCCESS_URL
        assert result["data"]["url"] == "https://mp/sandbox"

    async def test_production_uses_init_point(self, fake_crud):
        provider = _gateway(_provider(fake_crud, environment="production"), {("POST", "/checkout/preferences"): {
            "init_point": "https://mp/live", "sandbox_init_point": "https://mp/sandbox",
        }})
        result = await provider.initiate_payment({"user_id": "1", "amount": 100, "currency": "BRL", "type": "one_time"})
        assert result["data"]["url"] == "https://mp/live"

    @pytest.mark.parametrize("currency, amount", [("COP", 150050), ("CLP", 1)])
    async def test_whole_unit_currencies(self, fake_crud, currency, amount):
        provider = _gateway(_provider(fake_crud), {("POST", "/checkout/preferences"): {"init_point": "u"}})
        if currency == "COP":
            with pytest.raises(KirakException) as exc:
                await provider.initiate_payment({"user_id": "1", "amount": amount, "currency": currency, "type": "one_time"})
            assert exc.value.code == "AMOUNT_NOT_REPRESENTABLE"
            assert fake_crud.rows("transactions") == []
            return
        await provider.initiate_payment({"user_id": "1", "amount": amount, "currency": currency, "type": "one_time"})
        assert provider.calls[0].json["items"][0]["unit_price"] == 1

    async def test_cop_whole_pesos_are_sent_as_integers(self, fake_crud):
        provider = _gateway(_provider(fake_crud), {("POST", "/checkout/preferences"): {"init_point": "u"}})
        await provider.initiate_payment({"user_id": "1", "amount": 150000, "currency": "COP", "type": "one_time"})
        assert provider.calls[0].json["items"][0]["unit_price"] == 1500

    async def test_an_unknown_outcome_marks_the_row_failed(self, fake_crud):
        provider = _gateway(_provider(fake_crud), {("POST", "/checkout/preferences"): GatewayUnavailable("MERCADOPAGO", "x")})
        with pytest.raises(GatewayUnavailable):
            await provider.initiate_payment({"user_id": "1", "amount": 100, "currency": "BRL", "type": "one_time"})
        assert fake_crud.rows("transactions")[0]["payment_status"] == "failed"  # The buyer never got the checkout

    async def test_a_refusal_fails_the_row(self, fake_crud):
        refused = KirakException("bad", code="MERCADOPAGO_ERROR", status_code=400, details={"status": 400, "body": {}})
        provider = _gateway(_provider(fake_crud), {("POST", "/checkout/preferences"): refused})
        with pytest.raises(KirakException):
            await provider.initiate_payment({"user_id": "1", "amount": 100, "currency": "BRL", "type": "one_time"})
        assert fake_crud.rows("transactions")[0]["payment_status"] == "failed"

    async def test_saving_a_card_is_not_supported(self, fake_crud):
        from kirak.payments.operations.initiate_payment import _initiate_payment

        provider = _gateway(_provider(fake_crud), {})
        module = SimpleNamespace(_get_provider=lambda name=None: provider, _logger=MagicMock(), _kirak=fake_crud, require_auth=False)
        with pytest.raises(KirakException) as exc:
            await _initiate_payment(module, "transactions", {
                "user_id": "42", "amount": 1000, "currency": "BRL", "name": "Plan", "type": "one_time",
                "save_payment_method": True, "consent": {"text_version": "1"},
            })
        assert exc.value.status_code == 501


class TestPaymentWebhook:
    async def test_an_approved_payment_completes_once(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {("GET", "/v1/payments/999999999"): _payment()})

        result = await provider.handle_webhook(_notification("payment", 999999999))

        assert _event(result) == "payment_completed"
        assert (result["data"]["amount"], result["data"]["currency"]) == (10000, "BRL")
        row = fake_crud.rows("transactions")[0]
        assert row["payment_status"] == "completed"
        assert row["ipn_dump"]["mercadopago_payment_id"] == 999999999

    async def test_pix_pending_then_approved(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {("GET", "/v1/payments/999999999"): [
            _payment(status="pending", payment_method_id="pix"), _payment(payment_method_id="pix"),
        ]})

        first = await provider.handle_webhook(_notification("payment", 999999999, action="payment.created"))
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"
        assert _event(first) is None
        second = await provider.handle_webhook(_notification("payment", 999999999, action="payment.updated"))

        assert _event(second) == "payment_completed"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_a_rejected_attempt_keeps_the_checkout_open(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {("GET", "/v1/payments/999999999"): _payment(status="rejected")})

        result = await provider.handle_webhook(_notification("payment", 999999999))

        assert _event(result) is None
        row = fake_crud.rows("transactions")[0]
        assert row["payment_status"] == "pending"
        assert row["ipn_dump"]["last_failed_attempt"]["status"] == "rejected"

    @pytest.mark.parametrize("change", [
        {"transaction_amount": 99.99}, {"currency_id": "ARS"},
        {"metadata": {"kirak_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002"}}, {"metadata": {"kirak_instance": "other"}},
    ])
    async def test_a_mismatch_writes_nothing(self, fake_crud, change):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {("GET", "/v1/payments/999999999"): _payment(**change)})

        result = await provider.handle_webhook(_notification("payment", 999999999))

        assert _event(result) is None
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_metadata_without_kirak_ids_still_completes(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {("GET", "/v1/payments/999999999"): _payment(metadata={})})
        result = await provider.handle_webhook(_notification("payment", 999999999))
        assert _event(result) == "payment_completed"

    async def test_a_foreign_reference_writes_nothing(self, fake_crud):
        _row(fake_crud, payment_service="other")
        provider = _gateway(_provider(fake_crud), {("GET", "/v1/payments/999999999"): _payment()})

        result = await provider.handle_webhook(_notification("payment", 999999999))

        assert result["data"]["already_processed"] is True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_an_unknown_gateway_outcome_fails_the_webhook(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {("GET", "/v1/payments/999999999"): GatewayUnavailable("MERCADOPAGO", "x")})
        with pytest.raises(KirakException):
            await provider.handle_webhook(_notification("payment", 999999999))
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"
        assert fake_crud.rows("webhook_events") == []

    async def test_a_second_approved_payment_is_only_logged(self, fake_crud):
        _row(fake_crud, payment_status="completed", ipn_dump={"mercadopago_payment_id": 1})
        provider = _gateway(_provider(fake_crud), {("GET", "/v1/payments/999999999"): _payment()})

        result = await provider.handle_webhook(_notification("payment", 999999999))

        assert result["data"]["already_processed"] is True
        provider.logger.warning.assert_called_once()


class TestRefunds:
    def _completed(self, fake_crud, **overrides):
        return _row(fake_crud, payment_status="completed", ipn_dump={"mercadopago_payment_id": 999999999}, **overrides)

    async def test_refund_payment_records_an_approved_refund(self, fake_crud):
        self._completed(fake_crud)
        provider = _gateway(_provider(fake_crud), {("POST", "/v1/payments/999999999/refunds"): {
            "id": 55, "status": "approved", "amount": 40.0,
        }})

        result = await provider.refund_payment({"payment_id": "kirak-ref", "amount": 4000})

        call = provider.calls[0]
        assert call.json == {"amount": 40}
        assert len(call.headers["X-Idempotency-Key"]) == 36
        assert result["data"]["payment_status"] == "partially_refunded"
        assert fake_crud.rows("transactions")[0]["refunded_meta"]["refunds"][0]["id"] == "55"

    async def test_an_in_process_refund_is_recorded_later_by_the_webhook(self, fake_crud):
        self._completed(fake_crud)
        provider = _gateway(_provider(fake_crud), {
            ("POST", "/v1/payments/999999999/refunds"): {"id": 55, "status": "in_process", "amount": 100.0},
            ("GET", "/v1/payments/999999999"): _payment(status="refunded", refunds=[{"id": 55, "status": "approved", "amount": 100.0}]),
        })

        await provider.refund_payment({"payment_id": "kirak-ref"})
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"
        result = await provider.handle_webhook(_notification("payment", 999999999))

        assert _event(result) == "refund_completed"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "refunded"

    async def test_refunds_use_a_running_total_and_never_move_back(self, fake_crud):
        self._completed(fake_crud)
        refunds = [{"id": 1, "status": "approved", "amount": 30.0}, {"id": 2, "status": "approved", "amount": 70.0}]
        provider = _gateway(_provider(fake_crud), {("GET", "/v1/payments/999999999"): [
            _payment(refunds=refunds[:1]), _payment(refunds=refunds), _payment(refunds=refunds),
        ]})

        await provider.handle_webhook(_notification("payment", 999999999, action="a"))
        assert fake_crud.rows("transactions")[0]["payment_status"] == "partially_refunded"
        await provider.handle_webhook(_notification("payment", 999999999, action="b"))
        assert fake_crud.rows("transactions")[0]["payment_status"] == "refunded"
        again = await provider.handle_webhook(_notification("payment", 999999999, action="c"))

        assert again["data"]["already_processed"] is True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "refunded"

    async def test_a_retried_refund_reuses_its_key(self, fake_crud):
        self._completed(fake_crud)
        provider = _gateway(_provider(fake_crud), {("POST", "/v1/payments/999999999/refunds"): {
            "id": 55, "status": "in_process", "amount": 40.0,
        }})

        await provider.refund_payment({"payment_id": "kirak-ref", "amount": 4000, "idempotency_key": "r1"})
        await provider.refund_payment({"payment_id": "kirak-ref", "amount": 4000, "idempotency_key": "r1"})
        await provider.refund_payment({"payment_id": "kirak-ref", "amount": 4000, "idempotency_key": "r2"})

        keys = [call.headers["X-Idempotency-Key"] for call in provider.calls]
        assert keys[0] == keys[1] != keys[2]
        assert keys[0].startswith("kirak-") and "r1" not in keys[0]

    async def test_a_refund_before_completion_is_409(self, fake_crud):
        _row(fake_crud)
        with pytest.raises(KirakException) as exc:
            await _gateway(_provider(fake_crud), {}).refund_payment({"payment_id": "kirak-ref"})
        assert exc.value.status_code == 409


class TestVerify:
    async def test_a_confirmed_payment_sets_processing(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {("GET", "/v1/payments/search"): {"results": [_payment()]}})

        result = await provider.verify_payment({"payment_id": "kirak-ref"})

        assert result["data"]["status"] == "processing"

    async def test_a_redirect_id_of_another_reference_is_not_confirmed(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {("GET", "/v1/payments/5"): _payment(external_reference="kirak-other")})

        result = await provider.verify_payment({"payment_id": "kirak-ref", "mercadopago_payment_id": "5"})

        assert (result["data"]["outcome"], result["data"]["status"]) == ("not_confirmed", "pending")

    async def test_a_rejected_payment_never_fails_the_row(self, fake_crud):
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {("GET", "/v1/payments/search"): {"results": [_payment(status="rejected")]}})
        result = await provider.verify_payment({"payment_id": "kirak-ref"})
        assert result["data"]["status"] == "pending"


PLAN = {"id": "2c93", "status": "active", "reason": "Pro monthly", "auto_recurring": {
    "frequency": 1, "frequency_type": "months", "transaction_amount": 49.9, "currency_id": "BRL",
}}


class TestSubscriptions:
    async def _start(self, fake_crud, plan=PLAN):
        provider = _gateway(_provider(fake_crud), {
            ("GET", "/preapproval_plan/123"): plan,
            ("POST", "/preapproval"): {"id": "777", "status": "pending", "init_point": "https://mp/sub"},
        })
        provider.CURRENCY_EXPONENTS = dict(provider.CURRENCY_EXPONENTS)
        result = await provider.initiate_payment({
            "user_id": "42", "amount": 1, "currency": "BRL", "type": "subscription", "subscription_plan_id": "123",
            "payment_email": "buyer@example.com",
        })
        return provider, result

    async def test_start_copies_the_plan_and_binds_the_preapproval(self, fake_crud):
        provider, result = await self._start(fake_crud)

        body = provider.calls[1].json
        [row] = fake_crud.rows("transactions")
        [subscription] = fake_crud.rows("subscriptions")
        assert body["external_reference"] == row["transaction_id"]
        assert body["status"] == "pending" and body["back_url"] == SUCCESS_URL
        assert body["auto_recurring"] == {
            "frequency": 1, "frequency_type": "months", "transaction_amount": 49.9, "currency_id": "BRL",
        }
        assert (row["amount"], row["quantity"], row["subscription_id"]) == (4990, 1, "777")
        assert (subscription["subscription_id"], subscription["status"], subscription["user_id"]) == ("777", "incomplete", "42")
        assert result["data"]["url"] == "https://mp/sub"

    @pytest.mark.parametrize("plan, code", [
        ({**PLAN, "auto_recurring": {**PLAN["auto_recurring"], "currency_id": "ARS"}}, "PLAN_CURRENCY_MISMATCH"),
        ({**PLAN, "status": "inactive"}, "PLAN_NOT_ACTIVE"),
    ])
    async def test_a_bad_plan_saves_nothing(self, fake_crud, plan, code):
        with pytest.raises(KirakException) as exc:
            await self._start(fake_crud, plan)
        assert exc.value.code == code
        assert fake_crud.rows("transactions") == []

    async def test_a_relative_success_url_is_a_configuration_error(self, fake_crud):
        provider = _gateway(_provider(fake_crud, success_url="/paid"), {})
        with pytest.raises(KirakException) as exc:
            await provider.initiate_payment({
                "user_id": "42", "amount": 1, "currency": "BRL", "type": "subscription", "subscription_plan_id": "123",
                "payment_email": "a@b.c",
            })
        assert exc.value.code == "CONFIGURATION_ERROR"

    async def _authorized(self, provider, payment, auth_status="processed"):
        provider._responses_extra = None
        return {("GET", "/authorized_payments/88"): {
            "id": 88, "preapproval_id": "777", "status": auth_status,
            "payment": {"id": payment["id"], "status": payment["status"]},
        }, ("GET", f"/v1/payments/{payment['id']}"): payment}

    async def test_first_charge_then_renewal(self, fake_crud):
        provider, _ = await self._start(fake_crud)
        first = _payment(id=500, transaction_amount=49.9, external_reference=fake_crud.rows("transactions")[0]["transaction_id"], metadata={})
        _gateway(provider, await self._authorized(provider, first))

        completed = await provider.handle_webhook(_notification("subscription_authorized_payment", 88, action="a"))

        assert _event(completed) == "payment_completed"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"
        assert fake_crud.rows("subscriptions")[0]["status"] == "active"

        renewal = _payment(id=501, transaction_amount=49.9, metadata={})
        _gateway(provider, await self._authorized(provider, renewal))
        renewed = await provider.handle_webhook(_notification("subscription_authorized_payment", 88, action="b"))
        again = await provider.handle_webhook(_notification("subscription_authorized_payment", 88, action="c"))

        assert _event(renewed) == "subscription_renewed"
        assert again["data"]["already_processed"] is True
        renewals = [r for r in fake_crud.rows("transactions") if r["transaction_type"] == "subscription_renewal"]
        assert [(r["transaction_id"], r["amount"]) for r in renewals] == [("501", 4990)]

    async def test_a_renewal_refund_is_recorded_on_the_renewal_row(self, fake_crud):
        provider, _ = await self._start(fake_crud)
        reference = fake_crud.rows("transactions")[0]["transaction_id"]
        _gateway(provider, await self._authorized(provider, _payment(id=500, transaction_amount=49.9, external_reference=reference, metadata={})))
        await provider.handle_webhook(_notification("subscription_authorized_payment", 88, action="a"))
        renewal = _payment(id=501, transaction_amount=49.9, external_reference=reference, metadata={})
        _gateway(provider, await self._authorized(provider, renewal))
        await provider.handle_webhook(_notification("subscription_authorized_payment", 88, action="b"))
        _gateway(provider, {("GET", "/v1/payments/501"): {
            **renewal, "status": "refunded", "refunds": [{"id": 7, "status": "approved", "amount": 49.9}],
        }})

        result = await provider.handle_webhook(_notification("payment", 501))

        first, renewal_row = fake_crud.rows("transactions")
        assert _event(result) == "refund_completed"
        assert (first["payment_status"], renewal_row["payment_status"]) == ("completed", "refunded")

    async def test_concurrent_renewal_deliveries_record_one_row(self, fake_crud):
        provider, _ = await self._start(fake_crud)
        fake_crud.rows("transactions")[0]["payment_status"] = "completed"
        renewal = _payment(id=501, transaction_amount=49.9, metadata={})
        _gateway(provider, await self._authorized(provider, renewal))
        own_transaction = provider._own_transaction

        async def racing_lookup(reference):
            # Both deliveries look before either inserts.
            if str(reference) == "501":
                return None
            return await own_transaction(reference)

        provider._own_transaction = racing_lookup
        first = await provider.handle_webhook(_notification("subscription_authorized_payment", 88, action="a"))
        second = await provider.handle_webhook(_notification("subscription_authorized_payment", 88, action="b"))

        assert _event(first) == "subscription_renewed"
        assert second["data"]["already_processed"] is True
        assert [r["transaction_id"] for r in fake_crud.rows("transactions")].count("501") == 1

    async def test_a_subscription_payment_webhook_is_left_to_its_authorized_payment(self, fake_crud):
        provider, _ = await self._start(fake_crud)
        reference = fake_crud.rows("transactions")[0]["transaction_id"]
        _gateway(provider, {("GET", "/v1/payments/500"): _payment(id=500, external_reference=reference)})

        result = await provider.handle_webhook(_notification("payment", 500))

        assert result["data"]["already_processed"] is True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_a_retried_charge_sets_past_due_once(self, fake_crud):
        provider, _ = await self._start(fake_crud)
        fake_crud.rows("subscriptions")[0]["status"] = "active"
        _gateway(provider, {("GET", "/authorized_payments/88"): {
            "id": 88, "preapproval_id": "777", "status": "recycling", "payment": {"id": 9, "status": "rejected"},
        }})

        first = await provider.handle_webhook(_notification("subscription_authorized_payment", 88, action="a"))
        again = await provider.handle_webhook(_notification("subscription_authorized_payment", 88, action="b"))

        assert _event(first) == "subscription_past_due"
        assert again["data"]["already_processed"] is True

    @pytest.mark.parametrize("status, event", [("authorized", "subscription_updated"), ("cancelled", "subscription_cancelled")])
    async def test_preapproval_status(self, fake_crud, status, event):
        provider, _ = await self._start(fake_crud)
        _gateway(provider, {("GET", "/preapproval/777"): {
            "id": "777", "status": status, "next_payment_date": "2026-10-25T10:00:00.000-04:00",
            "auto_recurring": {"transaction_amount": 59.9, "currency_id": "BRL"},
        }})

        result = await provider.handle_webhook(_notification("subscription_preapproval", 777))

        assert _event(result) == event
        subscription = fake_crud.rows("subscriptions")[0]
        assert subscription["amount"] == 5990
        assert subscription["expires_on"] is not None

    async def test_a_cancelled_subscription_is_never_revived(self, fake_crud):
        provider, _ = await self._start(fake_crud)
        fake_crud.rows("subscriptions")[0]["status"] = "canceled"
        _gateway(provider, {("GET", "/preapproval/777"): {"id": "777", "status": "authorized"}})

        result = await provider.handle_webhook(_notification("subscription_preapproval", 777))

        assert result["data"]["already_processed"] is True
        assert fake_crud.rows("subscriptions")[0]["status"] == "canceled"

    async def test_a_foreign_preapproval_writes_nothing(self, fake_crud):
        provider = _gateway(_provider(fake_crud), {})
        result = await provider.handle_webhook(_notification("subscription_preapproval", 999))
        assert result["data"]["already_processed"] is True
        assert provider.calls == []

    async def test_cancel_pause_resume(self, fake_crud):
        provider = _gateway(_provider(fake_crud), {("PUT", "/preapproval/777"): {"id": "777", "status": "cancelled"}})

        result = await provider.cancel_subscription({"subscription_id": "777"})
        with pytest.raises(KirakException) as exc:
            await provider.cancel_subscription({"subscription_id": "777", "at_period_end": True})
        await provider.pause_subscription({"subscription_id": "777"})
        await provider.resume_subscription({"subscription_id": "777"})

        assert result["data"]["status"] == "canceled"
        assert exc.value.status_code == 501
        assert [call.json["status"] for call in provider.calls] == ["cancelled", "paused", "authorized"]

    async def test_update_moves_to_another_plans_amount(self, fake_crud):
        fake_crud.rows("subscriptions").append({"subscription_id": "777", "payment_service": "main", "plan_id": "123"})
        provider = _gateway(_provider(fake_crud), {
            ("GET", "/preapproval/777"): {"id": "777", "auto_recurring": {"frequency": 1, "frequency_type": "months", "currency_id": "BRL"}},
            ("GET", "/preapproval_plan/124"): {**PLAN, "auto_recurring": {**PLAN["auto_recurring"], "transaction_amount": 99.9}},
            ("PUT", "/preapproval/777"): {"id": "777", "status": "authorized"},
        })

        result = await provider.update_subscription({"subscription_id": "777", "new_plan_id": "124"})

        assert provider.calls[-1].json == {"auto_recurring": {"transaction_amount": 99.9, "currency_id": "BRL"}}
        assert result["data"]["amount"] == 9990
        assert fake_crud.rows("subscriptions")[0]["plan_id"] == "124"

    async def test_update_to_another_cycle_is_400(self, fake_crud):
        provider = _gateway(_provider(fake_crud), {
            ("GET", "/preapproval/777"): {"id": "777", "auto_recurring": {"frequency": 1, "frequency_type": "days", "currency_id": "BRL"}},
            ("GET", "/preapproval_plan/124"): PLAN,
        })
        with pytest.raises(KirakException) as exc:
            await provider.update_subscription({"subscription_id": "777", "new_plan_id": "124"})
        assert exc.value.code == "PLAN_INTERVAL_MISMATCH"


class TestDisputes:
    async def test_get_dispute(self, fake_crud):
        provider = _gateway(_provider(fake_crud), {("GET", "/v1/chargebacks/31"): {"id": "31", "status": "documentation_pending"}})
        result = await provider.get_dispute({"dispute_id": "31"})
        assert result["data"]["status"] == "documentation_pending"

    async def test_a_chargeback_is_reported_for_the_completing_payment(self, fake_crud):
        _row(fake_crud, payment_status="completed", ipn_dump={"mercadopago_payment_id": 999999999})
        provider = _gateway(_provider(fake_crud), {
            ("GET", "/v1/chargebacks/31"): {"id": "31", "status": "open", "amount": 100.0, "currency": "BRL", "payments": [999999999]},
            ("GET", "/v1/payments/999999999"): _payment(),
        })

        result = await provider.handle_webhook(_notification("topic_chargebacks_wh", 31, action="created"))

        assert _event(result) == "dispute_created"
        assert (result["data"]["amount"], result["data"]["transaction_id"]) == (10000, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001")
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_a_chargeback_of_another_attempt_is_foreign(self, fake_crud):
        _row(fake_crud, payment_status="completed", ipn_dump={"mercadopago_payment_id": 1})
        provider = _gateway(_provider(fake_crud), {
            ("GET", "/v1/chargebacks/31"): {"id": "31", "payments": [999999999]},
            ("GET", "/v1/payments/999999999"): _payment(),
        })
        result = await provider.handle_webhook(_notification("topic_chargebacks_wh", 31))
        assert result["data"]["already_processed"] is True

    async def test_evidence_is_not_supported(self):
        assert "dispute_evidence" not in _provider().capabilities


class TestJsonNumber:
    @pytest.mark.parametrize("value, sent", [("10", 10), ("10.5", 10.5), ("0.01", 0.01), ("123456.78", 123456.78)])
    def test_exact(self, value, sent):
        assert MercadoPagoProvider._json_number(Decimal(value)) == sent


def _route_client(provider):
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse
    from fastapi.testclient import TestClient

    from kirak.core.error_response import create_error_response
    from kirak.payments.payments import Payments
    from kirak.payments.router import get_router

    module = Payments()
    module._get_provider = lambda name=None: provider
    app = FastAPI()

    @app.exception_handler(KirakException)
    async def _handler(request: Request, exc: KirakException):
        return JSONResponse(status_code=exc.status_code, content=create_error_response(exc))

    app.include_router(get_router(module), prefix="/payments")
    return TestClient(app)


class TestWebhookRoute:
    def test_a_signed_notification_completes_through_the_route(self, fake_crud, payment_fixture):
        fixture = payment_fixture("mercadopago", "payment_notification")
        _row(fake_crud)
        provider = _gateway(_provider(fake_crud), {("GET", "/v1/payments/999999999"): _payment()})
        headers = {**fixture["headers"], "x-signature": _signature("999999999")}

        response = _route_client(provider).post(
            "/payments/webhook/main?data.id=999999999&type=payment", content=fixture["body"].encode(), headers=headers,
        )

        assert response.status_code == 200
        assert response.json()["data"]["event"] == "payment_completed"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    def test_a_wrong_signature_is_400(self, fake_crud, payment_fixture):
        fixture = payment_fixture("mercadopago", "payment_notification")
        provider = _gateway(_provider(fake_crud), {})
        headers = {**fixture["headers"], "x-signature": _signature("999999999", secret="other")}

        response = _route_client(provider).post(
            "/payments/webhook/main?data.id=999999999&type=payment", content=fixture["body"].encode(), headers=headers,
        )

        assert response.status_code == 400
        assert provider.calls == []

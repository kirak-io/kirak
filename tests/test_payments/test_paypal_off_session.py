# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""PayPal saved methods (Vault v3) and charge_off_session. Only the _paypal_http seam
is mocked.

Request and response shapes follow PayPal's Orders v2 and Vault v3 docs:
save during purchase with payment_source.paypal.attributes.vault{store_in_vault:
ON_SUCCESS, usage_type: MERCHANT}; the vault id at payment_source.paypal.attributes.
vault.id (status VAULTED); a later charge is one order create with vault_id +
stored_credential that comes back COMPLETED; DELETE /v3/vault/payment-tokens/{id}.
"""
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kirak.core.exceptions import KirakException
from kirak.payments.operations.payment_methods import _replay
from kirak.payments.services.paypal import PayPalProvider
from kirak.core.http import GatewayUnavailable
from tests.test_payments.conftest import fake_http, fake_id

ORDER_ID = "5O190127TN364715T"
CAPTURE_ID = "3C679366HH908993F"
VAULT_ID = "8kk8451t"
PAYPAL_CUSTOMER_ID = "wxj1234"
PAYER_EMAIL = "buyer@example.com"
CONSENT = {"text_version": "v1", "agreed_at": "2026-09-24T00:00:00+00:00", "ip": "1.2.3.4"}
ORDERS = ("POST", "/v2/checkout/orders")
GET_ORDER = ("GET", f"/v2/checkout/orders/{ORDER_ID}")


def _scoped_request_id(operation, user_id, key):
    return "kirak-" + hashlib.sha256(f"{operation}:{user_id}:{key}".encode("utf-8")).hexdigest()


def _provider(fake_crud):
    config = {
        "name": "main", "client_id": "cid", "client_secret": "csecret", "webhook_id": "WH",
        "success_url": "https://shop.example/ok", "cancel_url": "https://shop.example/cancel",
    }
    payments = SimpleNamespace(_kirak=fake_crud, logger=MagicMock())
    return PayPalProvider(config=config, payments=payments)


def _gateway(provider, routes):
    return fake_http(provider, "_paypal_http", routes)


def _paypal_error(status, issue=None):
    details = [{"issue": issue}] if issue else []
    return KirakException(
        f"PAYPAL gateway returned {status}", code="PAYPAL_ERROR", status_code=400,
        details={"status": status, "body": {"name": "UNPROCESSABLE_ENTITY", "details": details}},
    )


def _rate_limited():
    """What http.request_json raises for a 429: the call was not processed, outcome unknown."""
    return GatewayUnavailable(
        "PAYPAL", "PAYPAL gateway returned 429", details={"status": 429, "body": {"name": "RATE_LIMIT_REACHED"}},
    )


def _event(event_type, resource, event_id="WH-1"):
    return {"id": event_id, "event_type": event_type, "resource": resource}


async def _dispatch(provider, event):
    """Dispatch as handle_webhook does: the result's event_type defaults to the event's."""
    result = await provider._dispatch_event(event)
    result.setdefault("event_type", event["event_type"])
    return result


def _neutral(result):
    from kirak.payments.operations.webhook import neutral_event

    if result.get("already_processed"):
        return None
    return neutral_event(PayPalProvider.EVENT_MAP.get(result.get("event_type", "")))


def _vaulted_order(db_tid, vault_status="VAULTED", capture_status="COMPLETED", status="COMPLETED"):
    return {
        "id": ORDER_ID, "status": status,
        "payment_source": {"paypal": {
            "email_address": PAYER_EMAIL,
            "attributes": {"vault": {"id": VAULT_ID, "status": vault_status, "customer": {"id": PAYPAL_CUSTOMER_ID}}},
        }},
        "purchase_units": [{
            "custom_id": str(db_tid),
            "payments": {"captures": [{
                "id": CAPTURE_ID, "status": capture_status, "custom_id": str(db_tid),
                "amount": {"currency_code": "USD", "value": "15.00"},
            }]},
        }],
    }


def _sent_custom_id(fake_crud):
    """The custom_id charge_off_session sent: "<row id>:<kirak_ref>" (PayPal echoes it)."""
    row = fake_crud.rows("transactions")[0]
    return f"{row['id']}:{row['payment_meta']['kirak_ref']}"


def _capture_resource(db_tid, value="15.00", custom_id=None):
    return {
        "id": CAPTURE_ID, "status": "COMPLETED", "custom_id": custom_id or str(db_tid),
        "amount": {"currency_code": "USD", "value": value},
        "supplementary_data": {"related_ids": {"order_id": ORDER_ID}},
    }


def _saving_row(fake_crud, **fields):
    """A one-time order row whose buyer asked to save the PayPal account."""
    data = {
        "user_id": "42", "payment_status": "processing", "transaction_id": ORDER_ID, "amount": 1500,
        "net_amount": 1500, "currency": "USD", "payment_service": "main", "ipn_dump": {"order_id": ORDER_ID},
        "payment_meta": {"save_payment_method": True, "consent": CONSENT}, **fields,
    }
    fake_crud._ids["transactions"] = fake_crud._ids.get("transactions", 0) + 1
    data["id"] = fake_id(fake_crud._ids["transactions"])
    fake_crud.rows("transactions").append(data)
    return data


def _method(fake_crud, status="active", gateway_method_id=VAULT_ID, service="main"):
    row = {
        "method_key": f"{service}:{gateway_method_id}", "user_id": "42", "payment_service": service,
        "gateway_method_id": gateway_method_id, "gateway_customer_id": PAYPAL_CUSTOMER_ID,
        "method_type": "paypal", "status": status, "is_default": status == "active",
    }
    fake_crud._ids["payment_methods"] = fake_crud._ids.get("payment_methods", 0) + 1
    row["id"] = fake_id(fake_crud._ids["payment_methods"])
    fake_crud.rows("payment_methods").append(row)
    return row


def _charge_params(fake_crud, **overrides):
    method = _method(fake_crud) if not fake_crud.rows("payment_methods") else fake_crud.rows("payment_methods")[0]
    return {
        "user_id": "42", "amount": 1500, "currency": "USD", "name": "Usage", "idempotency_key": "k1",
        "initiated_by": {"role": "system", "user_id": None}, "method": dict(method), **overrides,
    }


class TestCapabilities:
    def test_saved_methods_and_off_session_are_reported(self, fake_crud):
        caps = _provider(fake_crud).capabilities
        assert {"payment_methods", "off_session"} <= caps

    def test_saves_during_payment(self):
        assert PayPalProvider.SAVES_DURING_PAYMENT is True

    async def test_setup_without_paying_and_token_attach_are_not_supported(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        for call in (provider.start_payment_method_setup, provider.attach_payment_method):
            with pytest.raises(KirakException) as ei:
                await call({"user_id": "42", "consent": CONSENT, "payment_method_token": "x"})
            assert (ei.value.code, ei.value.status_code) == ("NOT_SUPPORTED", 501)
        assert calls == []


class TestSaveDuringPayment:
    async def test_order_asks_paypal_to_vault_the_account(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {ORDERS: {
            "id": ORDER_ID, "status": "PAYER_ACTION_REQUIRED",
            "links": [{"href": "https://paypal.example/approve", "rel": "payer-action"}],
        }})

        await provider.initiate_payment({
            "user_id": "42", "amount": 1500, "currency": "USD", "name": "Pro", "type": "one_time",
            "save_payment_method": True, "consent": CONSENT, "payment_meta": {"order": "A1"},
        })

        paypal = calls[0].json["payment_source"]["paypal"]
        assert paypal["attributes"] == {"vault": {"store_in_vault": "ON_SUCCESS", "usage_type": "MERCHANT"}}
        assert paypal["experience_context"]["return_url"] == "https://shop.example/ok"
        [row] = fake_crud.rows("transactions")
        assert row["payment_meta"] == {
            "order": "A1", "save_payment_method": True, "consent": CONSENT, "kirak_ref": row["payment_meta"]["kirak_ref"],
        }

    async def test_order_without_the_flag_does_not_vault(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {ORDERS: {
            "id": ORDER_ID, "links": [{"href": "https://paypal.example/approve", "rel": "payer-action"}],
        }})

        await provider.initiate_payment({"user_id": "42", "amount": 1500, "currency": "USD", "name": "Pro", "type": "one_time"})

        assert "attributes" not in calls[0].json["payment_source"]["paypal"]
        assert list(fake_crud.rows("transactions")[0]["payment_meta"]) == ["kirak_ref"]

    async def test_a_subscription_cannot_save_a_method(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.initiate_payment({
                "user_id": "42", "amount": 1500, "currency": "USD", "name": "Pro", "type": "subscription",
                "subscription_plan_id": "P-1", "save_payment_method": True, "consent": CONSENT,
            })

        assert (ei.value.code, ei.value.status_code) == ("NOT_SUPPORTED", 501)
        assert calls == []
        assert fake_crud.rows("transactions") == []

    async def test_completion_saves_the_vaulted_account_before_claiming(self, fake_crud):
        provider = _provider(fake_crud)
        row = _saving_row(fake_crud)
        calls = _gateway(provider, {GET_ORDER: _vaulted_order(row["id"])})

        result = await _dispatch(provider, _event("PAYMENT.CAPTURE.COMPLETED", _capture_resource(row["id"])))

        assert _neutral(result) == "payment_completed"
        assert [(c.method, c.path) for c in calls] == [GET_ORDER]
        [method] = fake_crud.rows("payment_methods")
        assert method["gateway_method_id"] == VAULT_ID
        assert method["gateway_customer_id"] == PAYPAL_CUSTOMER_ID
        assert method["method_type"] == "paypal"
        assert method["status"] == "active" and method["is_default"] is True
        assert method["consent"] == CONSENT
        assert method["meta"] == {"email_address": PAYER_EMAIL}
        assert method["user_id"] == "42" and method["payment_service"] == "main"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_an_unknown_order_read_fails_before_the_claim_and_the_redelivery_saves(self, fake_crud):
        provider = _provider(fake_crud)
        row = _saving_row(fake_crud)
        _gateway(provider, {GET_ORDER: [GatewayUnavailable("PAYPAL", "timed out"), _vaulted_order(row["id"])]})
        event = _event("PAYMENT.CAPTURE.COMPLETED", _capture_resource(row["id"]))

        failed = await _dispatch(provider, event)

        assert failed["success"] is False
        assert fake_crud.rows("transactions")[0]["payment_status"] == "processing"
        assert fake_crud.rows("payment_methods") == []

        retried = await _dispatch(provider, event)

        assert _neutral(retried) == "payment_completed"
        assert fake_crud.rows("payment_methods")[0]["status"] == "active"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_a_rate_limited_order_read_is_unknown_too(self, fake_crud):
        provider = _provider(fake_crud)
        row = _saving_row(fake_crud)
        _gateway(provider, {GET_ORDER: _rate_limited()})

        result = await _dispatch(provider, _event("PAYMENT.CAPTURE.COMPLETED", _capture_resource(row["id"])))

        assert result["success"] is False
        assert fake_crud.rows("transactions")[0]["payment_status"] == "processing"

    async def test_a_refused_order_read_does_not_block_completion(self, fake_crud):
        provider = _provider(fake_crud)
        row = _saving_row(fake_crud)
        _gateway(provider, {GET_ORDER: _paypal_error(404, "INVALID_RESOURCE_ID")})

        result = await _dispatch(provider, _event("PAYMENT.CAPTURE.COMPLETED", _capture_resource(row["id"])))

        assert _neutral(result) == "payment_completed"
        assert fake_crud.rows("payment_methods") == []
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_an_order_paypal_did_not_vault_still_completes(self, fake_crud):
        provider = _provider(fake_crud)
        row = _saving_row(fake_crud)
        order = _vaulted_order(row["id"])
        del order["payment_source"]["paypal"]["attributes"]
        _gateway(provider, {GET_ORDER: order})

        result = await _dispatch(provider, _event("PAYMENT.CAPTURE.COMPLETED", _capture_resource(row["id"])))

        assert _neutral(result) == "payment_completed"
        assert fake_crud.rows("payment_methods") == []

    async def test_a_vault_not_yet_final_is_saved_pending(self, fake_crud):
        provider = _provider(fake_crud)
        row = _saving_row(fake_crud)
        _gateway(provider, {GET_ORDER: _vaulted_order(row["id"], vault_status="APPROVED")})

        await _dispatch(provider, _event("PAYMENT.CAPTURE.COMPLETED", _capture_resource(row["id"])))

        [method] = fake_crud.rows("payment_methods")
        assert method["status"] == "pending" and method["is_default"] is False

    async def test_a_settled_row_is_not_saved_again(self, fake_crud):
        """A late redelivery must not re-activate a method removed since."""
        provider = _provider(fake_crud)
        row = _saving_row(fake_crud, payment_status="completed", transaction_id=CAPTURE_ID)
        _method(fake_crud, status="revoked")
        calls = _gateway(provider, {})

        result = await _dispatch(provider, _event("PAYMENT.CAPTURE.COMPLETED", _capture_resource(row["id"])))

        assert result["already_processed"] is True
        assert calls == []
        assert fake_crud.rows("payment_methods")[0]["status"] == "revoked"

    async def test_a_row_without_the_flag_reads_nothing(self, fake_crud):
        provider = _provider(fake_crud)
        row = _saving_row(fake_crud, payment_meta={})
        calls = _gateway(provider, {})

        result = await _dispatch(provider, _event("PAYMENT.CAPTURE.COMPLETED", _capture_resource(row["id"])))

        assert _neutral(result) == "payment_completed"
        assert calls == []
        assert fake_crud.rows("payment_methods") == []


class TestVaultEvents:
    async def test_token_created_activates_a_pending_method(self, fake_crud):
        provider = _provider(fake_crud)
        _method(fake_crud, status="pending")
        resource = {"id": VAULT_ID, "customer": {"id": PAYPAL_CUSTOMER_ID}}

        first = await _dispatch(provider, _event("VAULT.PAYMENT-TOKEN.CREATED", resource))
        again = await _dispatch(provider, _event("VAULT.PAYMENT-TOKEN.CREATED", resource, event_id="WH-2"))

        assert _neutral(first) == "payment_method_saved"
        assert first["user_id"] == "42"
        assert again["already_processed"] is True
        assert fake_crud.rows("payment_methods")[0]["status"] == "active"

    async def test_token_created_for_an_unknown_token_writes_nothing(self, fake_crud):
        provider = _provider(fake_crud)
        _method(fake_crud, status="pending", service="other")

        result = await _dispatch(provider, _event("VAULT.PAYMENT-TOKEN.CREATED", {"id": VAULT_ID}))

        assert result["success"] is True and result["already_processed"] is True
        assert fake_crud.rows("payment_methods")[0]["status"] == "pending"

    async def test_token_deleted_revokes_the_method(self, fake_crud):
        provider = _provider(fake_crud)
        _method(fake_crud)

        first = await _dispatch(provider, _event("VAULT.PAYMENT-TOKEN.DELETED", {"id": VAULT_ID}))
        again = await _dispatch(provider, _event("VAULT.PAYMENT-TOKEN.DELETED", {"id": VAULT_ID}, event_id="WH-2"))

        assert _neutral(first) == "payment_method_removed"
        assert first["user_id"] == "42"
        assert again["already_processed"] is True
        assert fake_crud.rows("payment_methods")[0]["status"] == "revoked"

    async def test_token_deleted_of_another_instance_writes_nothing(self, fake_crud):
        provider = _provider(fake_crud)
        _method(fake_crud, service="other")

        result = await _dispatch(provider, _event("VAULT.PAYMENT-TOKEN.DELETED", {"id": VAULT_ID}))

        assert result["already_processed"] is True
        assert fake_crud.rows("payment_methods")[0]["status"] == "active"


class TestDetachAndDefault:
    async def test_detach_deletes_the_payment_token(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("DELETE", f"/v3/vault/payment-tokens/{VAULT_ID}"): None})

        result = await provider.detach_payment_method({"method": _method(fake_crud)})

        assert result["data"] == {}
        assert [(c.method, c.path) for c in calls] == [("DELETE", f"/v3/vault/payment-tokens/{VAULT_ID}")]

    async def test_a_refused_detach_raises(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {("DELETE", f"/v3/vault/payment-tokens/{VAULT_ID}"): _paypal_error(403, "NOT_AUTHORIZED")})

        with pytest.raises(KirakException):
            await provider.detach_payment_method({"method": _method(fake_crud)})

    async def test_set_default_is_local_only(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        result = await provider.set_default_payment_method({"method": _method(fake_crud)})

        assert result["data"] == {}
        assert calls == []


class TestCharge:
    async def test_creates_one_vault_order_after_saving_the_row(self, fake_crud):
        provider = _provider(fake_crud)
        seen_rows = []

        async def fake(method, path, *, json=None, content=None, headers=None):
            seen_rows.append([dict(r) for r in fake_crud.rows("transactions")])
            fake.call = SimpleNamespace(method=method, path=path, json=json, headers=headers)
            return _vaulted_order(fake_crud.rows("transactions")[0]["id"])

        provider._paypal_http = AsyncMock(side_effect=fake)

        await provider.charge_off_session(_charge_params(fake_crud))

        [before] = seen_rows
        [row] = before
        assert row["payment_status"] == "pending"
        assert row["idempotency_key"] == "k1"
        call = fake.call
        assert (call.method, call.path) == ORDERS
        assert call.json == {
            "intent": "CAPTURE",
            "purchase_units": [{
                "amount": {"currency_code": "USD", "value": "15.00"},
                "custom_id": f"{row['id']}:{row['payment_meta']['kirak_ref']}",
                "description": "Usage",
            }],
            "payment_source": {"paypal": {
                "vault_id": VAULT_ID,
                "stored_credential": {"payment_initiator": "MERCHANT", "usage": "SUBSEQUENT"},
            }},
        }
        assert call.headers == {"PayPal-Request-Id": _scoped_request_id("off_session", "42", "k1")}

    async def test_a_completed_order_leaves_completion_to_the_webhook(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {ORDERS: _vaulted_order(1)})

        result = await provider.charge_off_session(_charge_params(fake_crud))

        [row] = fake_crud.rows("transactions")
        assert result["data"] == {"transaction_id": row["id"], "status": "completed", "gateway_payment_id": CAPTURE_ID}
        assert row["payment_status"] == "processing"
        assert row["transaction_id"] == CAPTURE_ID
        assert row["ipn_dump"] == {"order_id": ORDER_ID, "capture_id": CAPTURE_ID, "capture_status": "COMPLETED"}

    async def test_a_pending_capture_is_processing(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {ORDERS: _vaulted_order(1, capture_status="PENDING")})

        result = await provider.charge_off_session(_charge_params(fake_crud))

        assert result["data"]["status"] == "processing"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "processing"

    async def test_a_declined_capture_is_failed_with_the_processor_code(self, fake_crud):
        provider = _provider(fake_crud)
        order = _vaulted_order(1, capture_status="DECLINED")
        order["purchase_units"][0]["payments"]["captures"][0]["processor_response"] = {"response_code": "5120"}
        _gateway(provider, {ORDERS: order})

        result = await provider.charge_off_session(_charge_params(fake_crud))

        assert result["data"]["status"] == "failed"
        assert result["data"]["decline_code"] == "5120"
        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "failed"
        assert row["ipn_dump"]["decline_code"] == "5120"

    async def test_a_payer_action_order_requires_action(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {ORDERS: {"id": ORDER_ID, "status": "PAYER_ACTION_REQUIRED", "links": []}})

        result = await provider.charge_off_session(_charge_params(fake_crud))

        assert result["data"]["status"] == "requires_action"
        assert "decline_code" not in result["data"]
        assert fake_crud.rows("transactions")[0]["payment_status"] == "requires_action"

    async def test_a_422_decline_is_failed_with_the_issue(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {ORDERS: _paypal_error(422, "INSTRUMENT_DECLINED")})

        result = await provider.charge_off_session(_charge_params(fake_crud))

        assert result["data"]["status"] == "failed"
        assert result["data"]["decline_code"] == "INSTRUMENT_DECLINED"
        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "failed"
        assert row["ipn_dump"]["decline_code"] == "INSTRUMENT_DECLINED"

    async def test_a_422_payer_action_requires_action(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {ORDERS: _paypal_error(422, "PAYER_ACTION_REQUIRED")})

        result = await provider.charge_off_session(_charge_params(fake_crud))

        assert result["data"]["status"] == "requires_action"
        assert "decline_code" not in result["data"]
        assert fake_crud.rows("transactions")[0]["payment_status"] == "requires_action"

    async def test_another_4xx_is_failed_and_raises(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {ORDERS: _paypal_error(400, "INVALID_PARAMETER_VALUE")})

        with pytest.raises(KirakException) as ei:
            await provider.charge_off_session(_charge_params(fake_crud))

        assert ei.value.code == "PAYPAL_ERROR"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "failed"

    @pytest.mark.parametrize("error", [
        GatewayUnavailable("PAYPAL", "PAYPAL request timed out"),
        GatewayUnavailable("PAYPAL", "PAYPAL gateway returned 503", details={"status": 503}),
        _rate_limited(),
    ])
    async def test_an_unknown_outcome_is_processing(self, fake_crud, error):
        provider = _provider(fake_crud)
        _gateway(provider, {ORDERS: error})

        result = await provider.charge_off_session(_charge_params(fake_crud))

        assert result["data"] == {"transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "status": "processing", "gateway_payment_id": None}
        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "processing"
        assert row["ipn_dump"]["outcome"] == "unknown"

    async def test_an_amount_paypal_cannot_take_saves_nothing(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException):
            await provider.charge_off_session(_charge_params(fake_crud, amount=1234567, currency="HUF"))

        assert calls == []
        assert fake_crud.rows("transactions") == []


class TestChargeWebhooks:
    async def test_capture_completed_completes_once(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {ORDERS: _vaulted_order(1)})
        charged = await provider.charge_off_session(_charge_params(fake_crud))
        tid = charged["data"]["transaction_id"]
        event = _event("PAYMENT.CAPTURE.COMPLETED", _capture_resource(tid))

        first = await _dispatch(provider, event)
        second = await _dispatch(provider, event)

        assert _neutral(first) == "payment_completed"
        assert first["amount"] == 1500
        assert second["already_processed"] is True
        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "completed"
        assert row["transaction_id"] == CAPTURE_ID

    async def test_webhook_first_then_the_response_does_not_downgrade(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {ORDERS: _vaulted_order(1)})
        original = provider._save_off_session_transaction

        async def save_then_webhook(params):
            tid = await original(params)
            await _dispatch(provider, _event("PAYMENT.CAPTURE.COMPLETED", _capture_resource(tid, custom_id=_sent_custom_id(fake_crud))))
            return tid

        provider._save_off_session_transaction = save_then_webhook

        await provider.charge_off_session(_charge_params(fake_crud))

        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "completed"
        assert row["transaction_id"] == CAPTURE_ID

    async def test_capture_declined_fails_the_charge(self, fake_crud):
        """An unknown-outcome charge later declined by webhook: the replay still has the
        processor's decline code."""
        provider = _provider(fake_crud)
        _gateway(provider, {ORDERS: GatewayUnavailable("PAYPAL", "timed out")})
        charged = await provider.charge_off_session(_charge_params(fake_crud))
        resource = dict(
            _capture_resource(charged["data"]["transaction_id"], custom_id=_sent_custom_id(fake_crud)), status="DECLINED",
            processor_response={"response_code": "5120"},
        )

        result = await _dispatch(provider, _event("PAYMENT.CAPTURE.DECLINED", resource))

        assert _neutral(result) == "payment_failed"
        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "failed"
        assert row["ipn_dump"]["decline_code"] == "5120"
        assert _replay(row)["data"]["decline_code"] == "5120"

    async def test_a_declined_webhook_keeps_the_charges_decline_code(self, fake_crud):
        """The webhook replaces ipn_dump; with no processor code of its own it must keep
        the one the charge call stored."""
        provider = _provider(fake_crud)
        _gateway(provider, {ORDERS: _paypal_error(422, "INSTRUMENT_DECLINED")})
        charged = await provider.charge_off_session(_charge_params(fake_crud))
        resource = dict(_capture_resource(charged["data"]["transaction_id"]), status="DECLINED")

        await _dispatch(provider, _event("PAYMENT.CAPTURE.DECLINED", resource))

        [row] = fake_crud.rows("transactions")
        assert row["ipn_dump"]["decline_code"] == "INSTRUMENT_DECLINED"
        assert _replay(row)["data"]["decline_code"] == "INSTRUMENT_DECLINED"


class TestReplay:
    """An idempotent replay reports the same gateway_payment_id as the first call."""

    async def test_a_completed_charge_replays_the_capture_id(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {ORDERS: _vaulted_order(1)})

        first = await provider.charge_off_session(_charge_params(fake_crud))

        [row] = fake_crud.rows("transactions")
        assert row["transaction_id"] == CAPTURE_ID
        assert _replay(row)["data"]["gateway_payment_id"] == first["data"]["gateway_payment_id"] == CAPTURE_ID

    async def test_a_declined_charge_replays_the_capture_id(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {ORDERS: _vaulted_order(1, capture_status="DECLINED")})

        first = await provider.charge_off_session(_charge_params(fake_crud))

        replay = _replay(fake_crud.rows("transactions")[0])["data"]
        assert replay["gateway_payment_id"] == first["data"]["gateway_payment_id"] == CAPTURE_ID
        assert replay["decline_code"] == first["data"]["decline_code"]

    async def test_a_payer_action_charge_replays_the_order_id(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {ORDERS: {"id": ORDER_ID, "status": "PAYER_ACTION_REQUIRED", "links": []}})

        first = await provider.charge_off_session(_charge_params(fake_crud))

        replay = _replay(fake_crud.rows("transactions")[0])["data"]
        assert replay["gateway_payment_id"] == first["data"]["gateway_payment_id"] == ORDER_ID


class TestRequestIdNamespace:
    async def test_one_key_gives_different_request_ids_per_operation(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {ORDERS: [
            {"id": ORDER_ID, "links": [{"href": "https://paypal.example/approve", "rel": "payer-action"}]},
            _vaulted_order(2),
        ]})

        await provider.initiate_payment({
            "user_id": "42", "amount": 1500, "currency": "USD", "name": "Pro", "type": "one_time",
            "idempotency_key": "k1",
        })
        await provider.charge_off_session(_charge_params(fake_crud))

        initiate_id, charge_id = (c.headers["PayPal-Request-Id"] for c in calls)
        assert initiate_id == _scoped_request_id("initiate", "42", "k1")
        assert charge_id == _scoped_request_id("off_session", "42", "k1")
        assert initiate_id != charge_id

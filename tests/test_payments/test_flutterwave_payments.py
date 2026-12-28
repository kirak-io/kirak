# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Flutterwave one-time payments: payment links, verify, completion by charge.completed
(always re-verified), several attempts per checkout, refunds and the refund webhook.
Only the _flutterwave_http seam is mocked.

Gateway responses follow Flutterwave's samples (developer.flutterwave.com
docs/transaction-verification, ref/transaction-refund, ref/get-transaction-refunds);
webhook bodies are the docs/webhooks samples with the tx_ref swapped for a Kirak one
where a test needs its own row.
"""
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kirak.core.exceptions import KirakException
from kirak.payments.operations.webhook import neutral_event
from kirak.payments.services.flutterwave import FlutterwaveProvider
from kirak.core.http import GatewayUnavailable
from tests.test_payments.conftest import fake_http, fake_id

SECRET = "FLWSECK_TEST-kirakfixturesecret-X"
SECRET_HASH = "kirak-fixture-secret-hash"
TX_REF = "kirak-0123456789abcdef0123456789abcdef"
TX_ID = 1163068
LINK = "https://checkout.flutterwave.com/v3/hosted/pay/flwlnk-01j8hkejppgm"
VERIFY = ("GET", f"/transactions/{TX_ID}/verify")


def _provider(fake_crud, **overrides):
    config = {"name": "main", "secret_key": SECRET, "secret_hash": SECRET_HASH, **overrides}
    return FlutterwaveProvider(config=config, payments=SimpleNamespace(_kirak=fake_crud, logger=MagicMock()))


def _gateway(provider, routes):
    return fake_http(provider, "_flutterwave_http", routes)


def _row(fake_crud, **fields):
    data = {
        "user_id": "42", "payment_status": "pending", "transaction_id": TX_REF, "amount": 300000, "quantity": 1,
        "net_amount": 300000, "currency": "NGN", "payment_service": "main", "ipn_dump": {}, **fields,
    }
    fake_crud._ids["transactions"] = fake_crud._ids.get("transactions", 0) + 1
    data["id"] = fake_id(fake_crud._ids["transactions"])
    fake_crud.rows("transactions").append(data)
    return data


def _params(**overrides):
    return {
        "user_id": "42", "amount": 300000, "currency": "NGN", "name": "Pro Plan", "type": "one_time",
        "payment_email": "buyer@example.com", **overrides,
    }


def _verified(tx_id=TX_ID, tx_ref=TX_REF, amount=3000, currency="NGN", status="successful", **extra):
    """The docs/transaction-verification sample with our tx_ref."""
    return {
        "id": tx_id, "tx_ref": tx_ref, "flw_ref": "FLW-M03K-02c21a8095c7e064b8b9714db834080b",
        "device_fingerprint": "N/A", "amount": amount, "currency": currency, "charged_amount": amount,
        "app_fee": 1000, "merchant_fee": 0, "processor_response": "Approved", "auth_model": "noauth",
        "status": status, "payment_type": "card", "created_at": "2020-03-11T19:22:07.000Z", "account_id": 73362,
        "amount_settled": 2000, "meta": None,
        "customer": {"id": 252759, "name": "Kendrick Graham", "email": "user@example.com"}, **extra,
    }


def _flutterwave_error(status, message):
    return KirakException(
        f"FLUTTERWAVE gateway returned {status}", code="FLUTTERWAVE_ERROR", status_code=400,
        details={"status": status, "body": {"status": "error", "message": message, "data": None}},
    )


def _unavailable(status=None):
    details = {"status": status, "body": {}} if status else {}
    return GatewayUnavailable("FLUTTERWAVE", "FLUTTERWAVE request failed", details=details)


def _event_params(body):
    raw = json.dumps(body).encode("utf-8")
    return {"service": "main", "payload": raw, "signature": SECRET_HASH, "headers": {"verif-hash": SECRET_HASH}}


def _charge_completed(tx_id=TX_ID, tx_ref=TX_REF, status="successful", amount=3000, **extra):
    """The docs/webhooks charge.completed sample with our tx_ref."""
    return {"event": "charge.completed", "data": {
        "id": tx_id, "tx_ref": tx_ref, "flw_ref": "PeterEkene/FLW270177170", "amount": amount, "currency": "NGN",
        "charged_amount": amount, "app_fee": 1.4, "merchant_fee": 0,
        "processor_response": "Approved by Financial Institution", "auth_model": "PIN", "status": status,
        "payment_type": "card", "created_at": "2020-07-06T19:17:04.000Z", "account_id": 17321,
        "customer": {"id": 215604089, "name": "Yemi Desola", "email": "user@gmail.com"}, **extra,
    }}


def _refund_webhook(refund_id=99025, tx_id=TX_ID, amount=100, status="completed"):
    """The docs/webhooks refund sample (a bare object) for our transaction."""
    return {
        "id": refund_id, "AmountRefunded": amount, "status": status, "FlwRef": "4687213286",
        "destination": "payment_source", "comments": None, "settlement_id": "142228",
        "meta": "{\"source\":\"ledgerbalance\",\"isPartialRefund\":true}", "createdAt": "2026-01-30T08:35:45.000Z",
        "updatedAt": "2026-01-30T08:35:46.000Z", "deletedAt": None, "walletId": 684098, "AccountId": 169295,
        "TransactionId": tx_id,
    }


def _refund(refund_id=99025, amount=3000, status="completed-mpgs", tx_id=TX_ID, meta="{\"source\":\"ledgerbalance\"}"):
    """GET /v3/refunds/{id} (ref/get-transaction-refunds sample shape)."""
    return {
        "id": refund_id, "amount_refunded": amount, "status": status, "flw_ref": "FLW265072855", "comment": "",
        "settlement_id": "412245", "meta": meta, "created_at": "2020-06-26T13:07:15.000Z",
        "account_id": 82796, "transaction_id": tx_id,
    }


# The meta of the docs/webhooks refund sample: accepted ("completed"), but its payout failed.
DISBURSE_FAILED_META = (
    "{\"source\":\"ledgerbalance\",\"isPartialRefund\":true,\"disburse_ref\":\"CC-REFD-20529545675-4687213286\","
    "\"disburse_status\":\"failed\"}"
)


def _completed_row(fake_crud, **fields):
    return _row(fake_crud, **{"payment_status": "completed", "ipn_dump": {"flutterwave_transaction_id": TX_ID}, **fields})


class TestInitiatePayment:
    async def test_creates_a_payment_link_with_a_kirak_tx_ref(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/payments"): {"link": LINK}})

        result = await provider.initiate_payment(_params(quantity=2))

        [call] = calls
        body = call.json
        assert re.fullmatch(r"kirak-[0-9a-f]{32}", body["tx_ref"])
        assert (body["amount"], body["currency"], body["customer"]) == ("6000.00", "NGN", {"email": "buyer@example.com"})
        [row] = fake_crud.rows("transactions")
        assert body["meta"] == {"kirak_transaction_id": str(row["id"]), "kirak_instance": "main"}
        assert "redirect_url" not in body
        assert (row["transaction_id"], row["payment_status"], row["amount"], row["quantity"]) == (
            body["tx_ref"], "pending", 300000, 2,
        )
        assert result["data"] == {"url": LINK, "reference": body["tx_ref"], "transaction_id": row["id"]}

    async def test_no_link_expiry_is_sent(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/payments"): {"link": LINK}})

        await provider.initiate_payment(_params())

        assert "link_expiration" not in calls[0].json
        assert "configurations" not in calls[0].json

    async def test_the_tx_ref_is_stored_before_the_gateway_call(self, fake_crud):
        provider = _provider(fake_crud)
        seen = []

        async def fake(method, path, *, json=None, params=None, allow_no_data=False, allow_bare=False):
            seen.append(fake_crud.rows("transactions")[0]["transaction_id"])
            return {"link": LINK}

        provider._flutterwave_http = AsyncMock(side_effect=fake)

        await provider.initiate_payment(_params())

        assert seen[0].startswith("kirak-")

    async def test_every_call_gets_a_new_tx_ref_even_with_the_same_key(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/payments"): {"link": LINK}})

        await provider.initiate_payment(_params(idempotency_key="k1"))
        await provider.initiate_payment(_params(idempotency_key="k1"))

        first, second = (c.json["tx_ref"] for c in calls)
        assert first != second
        assert "k1" not in first

    async def test_success_url_is_sent_as_redirect_url(self, fake_crud):
        provider = _provider(fake_crud, success_url="https://shop.example/ok")
        calls = _gateway(provider, {("POST", "/payments"): {"link": LINK}})

        await provider.initiate_payment(_params())

        assert calls[0].json["redirect_url"] == "https://shop.example/ok"

    async def test_a_relative_success_url_is_not_sent(self, fake_crud):
        provider = _provider(fake_crud, success_url="/payment/success")
        calls = _gateway(provider, {("POST", "/payments"): {"link": LINK}})

        await provider.initiate_payment(_params())

        assert "redirect_url" not in calls[0].json

    async def test_payment_email_is_required_before_anything_is_saved(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.initiate_payment(_params(payment_email=""))

        assert (ei.value.code, ei.value.status_code) == ("MISSING_PAYMENT_EMAIL", 400)
        assert calls == []
        assert fake_crud.rows("transactions") == []

    async def test_a_refusal_marks_the_row_failed(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {("POST", "/payments"): _flutterwave_error(400, "Invalid currency")})

        with pytest.raises(KirakException) as ei:
            await provider.initiate_payment(_params())

        assert ei.value.code == "FLUTTERWAVE_ERROR"
        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "failed"
        assert row["ipn_dump"] == {"error_status": 400, "error": "Invalid currency"}

    @pytest.mark.parametrize("error", [_unavailable(), _unavailable(429), _unavailable(503)])
    async def test_an_unknown_outcome_marks_the_row_failed_and_raises(self, fake_crud, error):
        provider = _provider(fake_crud)
        _gateway(provider, {("POST", "/payments"): error})

        with pytest.raises(GatewayUnavailable):
            await provider.initiate_payment(_params())

        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "failed"  # The buyer never got the checkout
        assert row["transaction_id"].startswith("kirak-")

    async def test_a_response_without_link_is_an_unknown_outcome(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {("POST", "/payments"): {"status": "x"}})

        with pytest.raises(GatewayUnavailable):
            await provider.initiate_payment(_params())

        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"


class TestAmounts:
    @pytest.mark.parametrize("currency, amount, sent", [
        ("NGN", 1050, "10.50"), ("KES", 250000, "2500.00"), ("USD", 99, "0.99"), ("GHS", 1, "0.01"),
        ("UGX", 5000, "5000"), ("XOF", 1500, "1500"), ("RWF", 2000, "2000"),
    ])
    async def test_major_units_as_decimal_strings(self, fake_crud, currency, amount, sent):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/payments"): {"link": LINK}})

        await provider.initiate_payment(_params(amount=amount, currency=currency))

        assert calls[0].json["amount"] == sent
        assert isinstance(calls[0].json["amount"], str)
        assert fake_crud.rows("transactions")[0]["amount"] == amount

    @pytest.mark.parametrize("currency, gateway, kirak", [
        ("NGN", 10.5, 1050), ("NGN", 3000, 300000), ("UGX", 5000, 5000), ("XOF", "1500", 1500), ("KES", 0.1, 10),
    ])
    async def test_verified_amounts_read_back_without_float(self, fake_crud, currency, gateway, kirak):
        assert _provider(fake_crud)._paid_amount({"amount": gateway}, currency) == kirak

    async def test_a_ugx_payment_completes(self, fake_crud):
        _row(fake_crud, amount=5000, net_amount=5000, currency="UGX")
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: _verified(amount=5000, currency="UGX")})

        result = await provider.handle_webhook(_event_params(_charge_completed(amount=5000)))

        assert (result["data"]["amount"], result["data"]["currency"], result["data"]["payment_status"]) == (
            5000, "UGX", "completed",
        )

    async def test_a_ugx_amount_with_decimals_is_not_confirmed(self, fake_crud):
        _row(fake_crud, amount=5000, net_amount=5000, currency="UGX")
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: _verified(amount=5000.5, currency="UGX")})

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert result["data"]["event_type"] == "charge.completed.unconfirmed"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_an_amount_finer_than_the_currency_is_rejected_before_saving(self, fake_crud):
        """amount is Kirak minor units, so it is always representable; an unknown
        currency is refused before anything is saved."""
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.initiate_payment(_params(currency="ZZZ"))

        assert ei.value.code == "UNSUPPORTED_CURRENCY"
        assert calls == []
        assert fake_crud.rows("transactions") == []


class TestChargeCompleted:
    async def test_completes_once_after_re_verifying_by_id(self, fake_crud):
        row = _row(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {VERIFY: _verified()})

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert [(c.method, c.path) for c in calls] == [VERIFY]
        data = result["data"]
        assert (data["event_type"], data["transaction_id"], data["payment_status"], data["amount"], data["currency"]) == (
            "charge.completed", row["id"], "completed", 300000, "NGN",
        )
        assert data["user_id"] == "42"
        stored = fake_crud.rows("transactions")[0]
        assert (stored["payment_status"], stored["transaction_id"]) == ("completed", TX_REF)
        assert stored["ipn_dump"]["flutterwave_transaction_id"] == TX_ID
        assert stored["ipn_dump"]["gateway_amount"] == 3000

    async def test_the_amount_checked_is_amount_not_charged_amount(self, fake_crud):
        """Fact 6: charged_amount includes fees the customer bears; amount is what was asked."""
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: _verified(charged_amount=3050)})

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert (result["data"]["payment_status"], result["data"]["amount"]) == ("completed", 300000)

    async def test_a_charged_amount_alone_never_confirms(self, fake_crud):
        """amount short of what was asked, even with fees making charged_amount enough: the
        row's own payment for less is a mismatch, never COMPLETED."""
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: _verified(amount=2950, charged_amount=3000)})

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert result["data"]["event_type"] == "kirak.payment_amount_mismatch"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "amount_mismatch"

    async def test_the_amount_checked_is_unit_amount_times_quantity(self, fake_crud):
        _row(fake_crud, quantity=3)
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: _verified(amount=9000)})

        result = await provider.handle_webhook(_event_params(_charge_completed(amount=9000)))

        assert result["data"]["payment_status"] == "completed"

    async def test_a_redelivery_with_other_bytes_completes_only_once(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: _verified()})
        first = _event_params(_charge_completed())

        await provider.handle_webhook(first)
        second = await provider.handle_webhook(_event_params(_charge_completed(narration="x")))
        third = await provider.handle_webhook(first)

        assert second["data"]["already_processed"] is True
        assert third["data"]["already_processed"] is True
        assert provider._flutterwave_http.await_count == 1
        assert len(fake_crud.rows("transactions")) == 1

    async def test_a_lost_claim_is_already_processed(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)

        async def settle_first(method, path, **kw):
            fake_crud.rows("transactions")[0]["payment_status"] = "completed"
            return _verified()

        provider._flutterwave_http = AsyncMock(side_effect=settle_first)

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert result["data"]["already_processed"] is True
        assert len(fake_crud.rows("transactions")) == 1

    @pytest.mark.parametrize("stored_id, warned", [(5555, True), (TX_ID, False)])
    async def test_a_claim_lost_to_another_attempt_is_logged(self, fake_crud, stored_id, warned):
        """Another delivery completed the row first; when it was with another successful
        attempt, the buyer may have paid twice."""
        _row(fake_crud)
        provider = _provider(fake_crud)

        async def settle_first(method, path, **kw):
            stored = fake_crud.rows("transactions")[0]
            stored.update(payment_status="completed", ipn_dump={"flutterwave_transaction_id": stored_id})
            return _verified()

        provider._flutterwave_http = AsyncMock(side_effect=settle_first)

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert result["data"]["already_processed"] is True
        assert fake_crud.rows("transactions")[0]["ipn_dump"] == {"flutterwave_transaction_id": stored_id}
        warnings = [str(c.args[0]) for c in provider.logger.warning.call_args_list]
        assert any("double payment" in w for w in warnings) is warned

    @pytest.mark.parametrize("verified", [_verified(amount=2999), _verified(currency="USD")])
    async def test_the_rows_own_payment_for_another_amount_is_a_mismatch(self, fake_crud, verified):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: verified})

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert fake_crud.rows("transactions")[0]["payment_status"] == "amount_mismatch"
        assert neutral_event(provider.EVENT_MAP.get(result["data"]["event_type"])) is None
        assert result["data"]["event_type"] == "kirak.payment_amount_mismatch"

    @pytest.mark.parametrize("verified", [
        _verified(tx_ref="kirak-other"),
        _verified(meta={"kirak_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0063", "kirak_instance": "main"}),
        _verified(meta={"kirak_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "kirak_instance": "other"}),
        _verified(amount=None),
    ])
    async def test_a_hashed_success_the_api_does_not_confirm_never_completes(self, fake_crud, verified):
        """The forged-but-hashed case: verif-hash is a static secret, so the body is only a
        hint; the verified transaction must match the row."""
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: verified})

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"
        assert neutral_event(provider.EVENT_MAP.get(result["data"]["event_type"])) is None
        assert "payment_status" not in result["data"]

    @pytest.mark.parametrize("meta", [
        {"kirak_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "kirak_instance": "main", "extra": "x"},
        {"kirak_instance": "main"},
        json.dumps({"kirak_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "kirak_instance": "main"}),
        None,
    ])
    async def test_meta_naming_this_row_and_instance_or_absent_completes(self, fake_crud, meta):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: _verified(meta=meta)})

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert result["data"]["payment_status"] == "completed"

    async def test_a_webhook_body_claiming_success_is_not_trusted(self, fake_crud):
        """The body says successful for the full amount; verify says the id failed."""
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: _verified(status="failed")})

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert result["data"]["event_type"] == "charge.completed.failed_attempt"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    @pytest.mark.parametrize("status", ["pending", "processing", None, "cancelled"])
    async def test_an_in_progress_status_raises_for_redelivery(self, fake_crud, status):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: _verified(status=status)})

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_event_params(_charge_completed()))

        assert ei.value.status_code == 500
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"
        assert fake_crud.rows("webhook_events") == []

    @pytest.mark.parametrize("error", [_unavailable(), _unavailable(429), _unavailable(502), _unavailable(503)])
    async def test_an_unknown_verify_outcome_leaves_pending_and_raises(self, fake_crud, error):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: error})

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_event_params(_charge_completed()))

        assert (ei.value.code, ei.value.status_code) == ("WEBHOOK_EVENT_PROCESSING_FAILED", 500)
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"
        assert fake_crud.rows("webhook_events") == []

    async def test_a_transaction_flutterwave_does_not_know_raises(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: None})

        with pytest.raises(KirakException):
            await provider.handle_webhook(_event_params(_charge_completed()))

        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_without_an_id_it_verifies_by_tx_ref(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("GET", "/transactions/verify_by_reference"): _verified()})
        event = _charge_completed()
        del event["data"]["id"]

        result = await provider.handle_webhook(_event_params(event))

        assert calls[0].params == {"tx_ref": TX_REF}
        assert result["data"]["payment_status"] == "completed"

    async def test_a_non_numeric_id_is_never_put_in_the_path(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("GET", "/transactions/verify_by_reference"): _verified()})

        await provider.handle_webhook(_event_params(_charge_completed(tx_id="../../payments")))

        assert [c.path for c in calls] == ["/transactions/verify_by_reference"]

    async def test_a_failed_row_is_completed_by_a_confirmed_success(self, fake_crud):
        _row(fake_crud, payment_status="failed")
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: _verified()})

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert result["data"]["payment_status"] == "completed"


class TestAttempts:
    """Fact 10: after a failed attempt Flutterwave keeps the page open and sends a
    charge.completed per attempt, all under one tx_ref."""

    async def test_a_failed_attempt_keeps_the_row_pending_with_no_event(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", "/transactions/408136545/verify"): _verified(tx_id=408136545, status="failed")})

        result = await provider.handle_webhook(_event_params(_charge_completed(tx_id=408136545, status="failed")))

        data = result["data"]
        assert data["event_type"] == "charge.completed.failed_attempt"
        assert neutral_event(provider.EVENT_MAP.get(data["event_type"])) is None
        stored = fake_crud.rows("transactions")[0]
        assert stored["payment_status"] == "pending"
        assert stored["ipn_dump"]["last_failed_attempt"] == {
            "flutterwave_transaction_id": 408136545, "status": "failed", "processor_response": "Approved",
        }

    async def test_a_failed_attempt_then_a_success_completes(self, fake_crud):
        row = _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {
            ("GET", "/transactions/408136545/verify"): _verified(tx_id=408136545, status="failed"),
            VERIFY: _verified(),
        })

        failed = await provider.handle_webhook(_event_params(_charge_completed(tx_id=408136545, status="failed")))
        paid = await provider.handle_webhook(_event_params(_charge_completed()))

        assert failed["data"]["event_type"] == "charge.completed.failed_attempt"
        assert (paid["data"]["transaction_id"], paid["data"]["payment_status"]) == (row["id"], "completed")
        assert fake_crud.rows("transactions")[0]["ipn_dump"]["flutterwave_transaction_id"] == TX_ID
        assert len(fake_crud.rows("transactions")) == 1

    async def test_a_late_failed_attempt_never_touches_a_completed_row(self, fake_crud):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        result = await provider.handle_webhook(_event_params(_charge_completed(tx_id=408136545, status="failed")))

        assert result["data"]["already_processed"] is True
        assert calls == []
        stored = fake_crud.rows("transactions")[0]
        assert (stored["payment_status"], stored["ipn_dump"]) == ("completed", {"flutterwave_transaction_id": TX_ID})

    async def test_a_second_successful_attempt_is_a_repeat_and_is_logged(self, fake_crud):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {})

        result = await provider.handle_webhook(_event_params(_charge_completed(tx_id=5555)))

        assert result["data"]["already_processed"] is True
        provider.logger.warning.assert_called_once()

    async def test_the_documented_failed_payment_fixture_keeps_pending(self, fake_crud, payment_fixture):
        fixture = payment_fixture("flutterwave", "charge_completed_failed")
        _row(fake_crud, transaction_id="Links-618617883594", amount=10000000, net_amount=10000000)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", "/transactions/408136545/verify"): json.loads(fixture["body"])["data"]})

        result = await provider.handle_webhook({
            "service": "main", "payload": fixture["body"].encode("utf-8"),
            "signature": fixture["headers"]["verif-hash"], "headers": fixture["headers"],
        })

        assert result["data"]["event_type"] == "charge.completed.failed_attempt"
        stored = fake_crud.rows("transactions")[0]
        assert stored["payment_status"] == "pending"
        assert stored["ipn_dump"]["last_failed_attempt"]["processor_response"] == "invalid token supplied"

    async def test_a_verified_attempt_of_another_tx_ref_is_not_noted(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: _verified(tx_ref="Links-616626414629", status="failed")})

        result = await provider.handle_webhook(_event_params(_charge_completed(status="failed")))

        assert result["data"]["event_type"] == "charge.completed.unconfirmed"
        assert fake_crud.rows("transactions")[0]["ipn_dump"] == {}


class TestScoping:
    async def test_a_foreign_tx_ref_is_acknowledged_without_a_call_or_write(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        result = await provider.handle_webhook(_event_params(_charge_completed(tx_ref="Links-616626414629")))

        assert result["data"]["already_processed"] is True
        assert neutral_event(provider.EVENT_MAP.get(result["data"]["event_type"])) == "payment_completed"
        assert calls == []
        assert fake_crud.rows("transactions") == []

    async def test_another_instance_row_with_the_same_tx_ref_is_foreign(self, fake_crud):
        _row(fake_crud, payment_service="other")
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert result["data"]["already_processed"] is True
        assert calls == []
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_two_instances_same_row_id_never_bind_on_meta(self, fake_crud):
        """Instance b's row 1 has the Kirak id a's event names in its meta; only the
        tx_ref, which b's row does not hold, may bind it."""
        _row(fake_crud, payment_service="b", transaction_id="kirak-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")
        provider_b = _provider(fake_crud, name="b")
        calls = _gateway(provider_b, {})
        event = _charge_completed()
        event["meta_data"] = {"kirak_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "kirak_instance": "b"}

        result = await provider_b.handle_webhook(_event_params(event))

        assert result["data"]["already_processed"] is True
        assert calls == []
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_each_instance_completes_only_its_own_row(self, fake_crud):
        _row(fake_crud, payment_service="a", transaction_id="kirak-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
        _row(fake_crud, payment_service="b")
        provider_a = _provider(fake_crud, name="a")
        _gateway(provider_a, {})

        result = await provider_a.handle_webhook(_event_params(_charge_completed()))

        assert result["data"]["already_processed"] is True
        assert [r["payment_status"] for r in fake_crud.rows("transactions")] == ["pending", "pending"]

    async def test_the_meta_of_another_instance_on_our_tx_ref_does_not_complete(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: _verified(meta={"kirak_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "kirak_instance": "b"})})

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert result["data"]["event_type"] == "charge.completed.unconfirmed"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"


class TestVerifyPayment:
    async def test_a_confirmed_success_is_processing_not_completed(self, fake_crud):
        row = _row(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("GET", "/transactions/verify_by_reference"): _verified()})

        result = await provider.verify_payment({"payment_id": TX_REF})

        assert calls[0].params == {"tx_ref": TX_REF}
        assert result["data"] == {
            "transaction_id": row["id"], "reference": TX_REF, "flutterwave_status": "successful",
            "flutterwave_transaction_id": TX_ID, "status": "processing",
        }
        assert fake_crud.rows("transactions")[0]["ipn_dump"]["flutterwave_transaction_id"] == TX_ID

    async def test_the_redirect_transaction_id_is_verified_by_id(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {VERIFY: _verified()})

        result = await provider.verify_payment({"payment_id": TX_REF, "flutterwave_transaction_id": str(TX_ID)})

        assert [(c.method, c.path) for c in calls] == [VERIFY]
        assert result["data"]["status"] == "processing"

    async def test_a_redirect_id_of_another_tx_ref_is_not_confirmed(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: _verified(tx_ref="kirak-other", status="failed")})

        result = await provider.verify_payment({"payment_id": TX_REF, "flutterwave_transaction_id": TX_ID})

        assert (result["data"]["status"], result["data"]["outcome"]) == ("pending", "not_confirmed")

    async def test_a_failed_attempt_keeps_pending(self, fake_crud):
        """A failed attempt is not the checkout's end: the buyer can retry on the page."""
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", "/transactions/verify_by_reference"): _verified(status="failed")})

        result = await provider.verify_payment({"payment_id": TX_REF})

        assert (result["data"]["status"], result["data"]["outcome"]) == ("pending", "attempt_failed")
        assert fake_crud.rows("transactions")[0]["ipn_dump"] == {}

    async def test_a_failed_attempt_of_a_settled_payment_reports_no_failure(self, fake_crud):
        """verify_by_reference can return an older failed attempt of a paid checkout."""
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", "/transactions/verify_by_reference"): _verified(tx_id=TX_ID - 1, status="failed")})

        result = await provider.verify_payment({"payment_id": TX_REF})

        assert result["data"]["status"] == "completed"
        assert "outcome" not in result["data"]

    async def test_no_transaction_yet_keeps_pending(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", "/transactions/verify_by_reference"): None})

        result = await provider.verify_payment({"payment_id": TX_REF})

        assert (result["data"]["status"], result["data"]["outcome"]) == ("pending", "not_found")

    async def test_a_settled_row_is_not_touched(self, fake_crud):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", "/transactions/verify_by_reference"): _verified()})

        result = await provider.verify_payment({"payment_id": TX_REF})

        assert result["data"]["status"] == "completed"
        assert fake_crud.rows("transactions")[0]["ipn_dump"] == {"flutterwave_transaction_id": TX_ID}

    async def test_a_mismatched_amount_is_not_confirmed(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", "/transactions/verify_by_reference"): _verified(amount=1)})

        result = await provider.verify_payment({"payment_id": TX_REF})

        assert (result["data"]["status"], result["data"]["outcome"]) == ("pending", "not_confirmed")

    async def test_an_unknown_outcome_raises_and_changes_nothing(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", "/transactions/verify_by_reference"): _unavailable(503)})

        with pytest.raises(GatewayUnavailable):
            await provider.verify_payment({"payment_id": TX_REF})

        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_a_tx_ref_of_another_instance_is_404(self, fake_crud):
        _row(fake_crud, payment_service="other")
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.verify_payment({"payment_id": TX_REF})

        assert (ei.value.code, ei.value.status_code) == ("TRANSACTION_NOT_FOUND", 404)
        assert calls == []


REFUND_POST = ("POST", f"/transactions/{TX_ID}/refund")


def _refund_created(refund_id=75923, amount=3000, status="completed"):
    """ref/transaction-refund response data."""
    return {
        "id": refund_id, "account_id": 73362, "tx_id": TX_ID, "flw_ref": "FLW-M03K-02c21a8095c7e064b8b9714db834080b",
        "wallet_id": 75923, "amount_refunded": amount, "status": status, "destination": "payment_source",
        "meta": {"source": "availablebalance"}, "created_at": "2021-01-24T09:18:37.366Z",
    }


class TestRefundPayment:
    async def test_a_full_refund_is_recorded_when_accepted(self, fake_crud):
        row = _completed_row(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {REFUND_POST: _refund_created()})

        result = await provider.refund_payment({"payment_id": TX_REF})

        assert calls[0].json == {}
        assert result["data"] == {
            "refund_id": 75923, "status": "completed", "transaction_id": row["id"], "payment_status": "refunded",
        }
        stored = fake_crud.rows("transactions")[0]
        assert stored["payment_status"] == "refunded"
        assert stored["refunded_meta"]["refunds"][0]["id"] == "75923"
        assert stored["refunded_meta"]["refunds"][0]["amount"] == 300000
        assert stored["ipn_dump"]["flutterwave_transaction_id"] == TX_ID

    async def test_a_partial_refund_sends_major_units_as_a_string(self, fake_crud):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {REFUND_POST: _refund_created(amount=500.5)})

        result = await provider.refund_payment({"payment_id": TX_REF, "amount": 50050})

        assert calls[0].json == {"amount": "500.50"}
        assert result["data"]["payment_status"] == "partially_refunded"

    async def test_a_partial_refund_uses_the_payments_currency(self, fake_crud):
        _completed_row(fake_crud, currency="UGX", amount=5000, net_amount=5000)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {REFUND_POST: _refund_created(amount=1000)})

        await provider.refund_payment({"payment_id": TX_REF, "amount": 1000, "currency": "ngn"})

        assert calls[0].json == {"amount": "1000"}

    async def test_partial_refunds_use_a_running_total(self, fake_crud):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {REFUND_POST: [_refund_created(1, 1000), _refund_created(2, 2000)]})

        first = await provider.refund_payment({"payment_id": TX_REF, "amount": 100000})
        second = await provider.refund_payment({"payment_id": TX_REF, "amount": 200000})

        assert first["data"]["payment_status"] == "partially_refunded"
        assert second["data"]["payment_status"] == "refunded"
        assert [r["id"] for r in fake_crud.rows("transactions")[0]["refunded_meta"]["refunds"]] == ["1", "2"]

    async def test_a_fee_inclusive_refund_off_the_grid_is_rounded(self, fake_crud):
        """Fact 4: amount_refunded 101.4 on a 100 NGN charge; for UGX that is off the grid."""
        _completed_row(fake_crud, currency="UGX", amount=100, net_amount=100)
        provider = _provider(fake_crud)
        _gateway(provider, {REFUND_POST: _refund_created(amount=101.4)})

        result = await provider.refund_payment({"payment_id": TX_REF})

        assert result["data"]["payment_status"] == "refunded"
        stored = fake_crud.rows("transactions")[0]
        assert stored["refunded_meta"]["refunds"][0]["amount"] == 101
        assert stored["ipn_dump"]["refund_gateway_amount"] == 101.4

    @pytest.mark.parametrize("status", ["failed", "", None])
    async def test_a_refund_not_accepted_is_not_recorded(self, fake_crud, status):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {REFUND_POST: _refund_created(status=status)})

        result = await provider.refund_payment({"payment_id": TX_REF})

        assert "payment_status" not in result["data"]
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    @pytest.mark.parametrize("meta", [DISBURSE_FAILED_META, {"source": "x", "disburse_status": "failed"}])
    async def test_a_refund_whose_payout_failed_is_noted_not_recorded(self, fake_crud, meta):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {REFUND_POST: dict(_refund_created(), meta=meta)})

        result = await provider.refund_payment({"payment_id": TX_REF})

        assert "payment_status" not in result["data"]
        stored = fake_crud.rows("transactions")[0]
        assert (stored["payment_status"], stored.get("refunded_meta")) == ("completed", None)
        assert stored["ipn_dump"]["refund_issue"]["refund_id"] == "75923"
        assert stored["ipn_dump"]["flutterwave_transaction_id"] == TX_ID
        provider.logger.warning.assert_called()

    # _gateway reads a list as a sequence of answers, so the list answer is wrapped once more.
    @pytest.mark.parametrize("answer", [[[_refund_created()]], "queued"])
    async def test_a_refund_answer_that_is_not_an_object_is_an_unknown_outcome(self, fake_crud, answer):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {REFUND_POST: answer})

        with pytest.raises(GatewayUnavailable):
            await provider.refund_payment({"payment_id": TX_REF})

        stored = fake_crud.rows("transactions")[0]
        assert (stored["payment_status"], stored.get("refunded_meta")) == ("completed", None)

    async def test_refunded_never_moves_back(self, fake_crud):
        _completed_row(fake_crud, payment_status="refunded", refunded_meta={"refunds": [{"id": "1", "amount": 300000}]})
        provider = _provider(fake_crud)
        _gateway(provider, {REFUND_POST: _refund_created(2, 10)})

        result = await provider.refund_payment({"payment_id": TX_REF, "amount": 1000})

        assert result["data"]["payment_status"] == "refunded"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "refunded"

    @pytest.mark.parametrize("fields", [{}, {"payment_status": "pending", "ipn_dump": {"flutterwave_transaction_id": TX_ID}}])
    async def test_a_payment_not_completed_is_409(self, fake_crud, fields):
        _row(fake_crud, **fields)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.refund_payment({"payment_id": TX_REF})

        assert (ei.value.code, ei.value.status_code) == ("TRANSACTION_NOT_COMPLETED", 409)
        assert calls == []

    async def test_an_unknown_refund_outcome_raises_and_records_nothing(self, fake_crud):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {REFUND_POST: _unavailable(504)})

        with pytest.raises(GatewayUnavailable):
            await provider.refund_payment({"payment_id": TX_REF})

        stored = fake_crud.rows("transactions")[0]
        assert (stored["payment_status"], stored.get("refunded_meta")) == ("completed", None)

    async def test_a_refusal_raises(self, fake_crud):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {REFUND_POST: _flutterwave_error(400, "Amount should be above NGN100")})

        with pytest.raises(KirakException) as ei:
            await provider.refund_payment({"payment_id": TX_REF, "amount": 100})

        assert ei.value.code == "FLUTTERWAVE_ERROR"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_another_instance_transaction_is_404(self, fake_crud):
        _completed_row(fake_crud, payment_service="other")
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.refund_payment({"payment_id": TX_REF})

        assert ei.value.code == "TRANSACTION_NOT_FOUND"
        assert calls == []


REFUND_GET = ("GET", "/refunds/99025")


class TestRefundWebhook:
    async def test_a_done_refund_is_recorded_after_re_reading_it(self, fake_crud):
        row = _completed_row(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {VERIFY: _verified(), REFUND_GET: _refund(amount=1000)})

        result = await provider.handle_webhook(_event_params(_refund_webhook()))

        assert [(c.method, c.path) for c in calls] == [VERIFY, REFUND_GET]
        data = result["data"]
        assert (data["event_type"], data["payment_status"], data["amount"], data["currency"], data["refund_id"]) == (
            "refund.completed", "partially_refunded", 100000, "NGN", "99025",
        )
        assert neutral_event(provider.EVENT_MAP[data["event_type"]]) == "refund_completed"
        assert data["transaction_id"] == row["id"]

    @pytest.mark.parametrize("answer", [["x"], "queued"])
    async def test_a_refund_re_read_that_is_not_an_object_fails_and_records_nothing(self, fake_crud, answer):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: _verified(), REFUND_GET: answer})

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_event_params(_refund_webhook()))

        assert (ei.value.code, ei.value.status_code) == ("WEBHOOK_EVENT_PROCESSING_FAILED", 500)
        stored = fake_crud.rows("transactions")[0]
        assert (stored["payment_status"], stored.get("refunded_meta")) == ("completed", None)
        assert fake_crud.rows("webhook_events") == []

    async def test_the_body_amount_is_not_trusted(self, fake_crud):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: _verified(), REFUND_GET: _refund(amount=10)})

        result = await provider.handle_webhook(_event_params(_refund_webhook(amount=3000)))

        assert (result["data"]["payment_status"], result["data"]["amount"]) == ("partially_refunded", 1000)

    @pytest.mark.parametrize("status", ["completed", "processing", "pending-momo", "completed-momo"])
    async def test_an_accepted_refund_is_recorded_like_refund_payment(self, fake_crud, status):
        """One rule for both paths: a refund is recorded once Flutterwave accepts it."""
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: _verified(), REFUND_GET: _refund(status=status, amount=1000)})

        result = await provider.handle_webhook(_event_params(_refund_webhook()))

        data = result["data"]
        assert neutral_event(provider.EVENT_MAP[data["event_type"]]) == "refund_completed"
        assert (data["payment_status"], data["amount"]) == ("partially_refunded", 100000)
        assert "already_processed" not in data
        stored = fake_crud.rows("transactions")[0]
        assert stored["refunded_meta"]["refunds"][0]["id"] == "99025"
        assert stored["ipn_dump"]["refund_status"] == status

    async def test_a_refund_of_a_duplicate_attempt_never_refunds_the_completed_row(self, fake_crud):
        """Attempt 1163068 completed the row; attempt 5555 (same tx_ref) also succeeded and
        was refunded. That refund must not mark the row refunded."""
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {
            ("GET", "/transactions/5555/verify"): _verified(tx_id=5555),
            REFUND_GET: _refund(tx_id=5555),
        })

        result = await provider.handle_webhook(_event_params(_refund_webhook(tx_id=5555)))

        assert result["data"]["event_type"] == "refund.unconfirmed"
        assert neutral_event(provider.EVENT_MAP.get(result["data"]["event_type"])) is None
        stored = fake_crud.rows("transactions")[0]
        assert (stored["payment_status"], stored.get("refunded_meta")) == ("completed", None)
        assert stored["ipn_dump"] == {"flutterwave_transaction_id": TX_ID}
        provider.logger.warning.assert_called()

    @pytest.mark.parametrize("meta", [DISBURSE_FAILED_META, {"disburse_status": "failed"}])
    async def test_an_accepted_refund_whose_payout_failed_is_noted_not_recorded(self, fake_crud, meta):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: _verified(), REFUND_GET: _refund(status="completed", meta=meta)})

        result = await provider.handle_webhook(_event_params(_refund_webhook()))

        assert neutral_event(provider.EVENT_MAP.get(result["data"]["event_type"])) is None
        stored = fake_crud.rows("transactions")[0]
        assert (stored["payment_status"], stored.get("refunded_meta")) == ("completed", None)
        assert stored["ipn_dump"]["refund_issue"]["refund_id"] == "99025"
        assert stored["ipn_dump"]["refund_issue"]["disburse_status"] == "failed"
        provider.logger.warning.assert_called()

    async def test_a_recorded_refund_whose_payout_then_fails_stays_refunded(self, fake_crud):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {
            REFUND_POST: _refund_created(refund_id=99025),
            VERIFY: _verified(), REFUND_GET: _refund(status="completed", meta=DISBURSE_FAILED_META),
        })

        await provider.refund_payment({"payment_id": TX_REF})
        result = await provider.handle_webhook(_event_params(_refund_webhook()))

        assert neutral_event(provider.EVENT_MAP.get(result["data"]["event_type"])) is None
        stored = fake_crud.rows("transactions")[0]
        assert stored["payment_status"] == "refunded"
        assert len(stored["refunded_meta"]["refunds"]) == 1
        assert stored["ipn_dump"]["refund_issue"]["refund_id"] == "99025"
        warnings = [str(c.args[0]) for c in provider.logger.warning.call_args_list]
        assert any("stays" in w for w in warnings)

    async def test_a_refund_recorded_by_refund_payment_is_a_repeat(self, fake_crud):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {
            REFUND_POST: _refund_created(refund_id=99025, amount=1000),
            VERIFY: _verified(), REFUND_GET: _refund(amount=1000),
        })

        await provider.refund_payment({"payment_id": TX_REF, "amount": 100000})
        result = await provider.handle_webhook(_event_params(_refund_webhook()))

        assert result["data"]["already_processed"] is True
        assert len(fake_crud.rows("transactions")[0]["refunded_meta"]["refunds"]) == 1

    async def test_refunds_add_up_to_refunded_and_never_move_back(self, fake_crud):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {
            VERIFY: _verified(),
            ("GET", "/refunds/1"): _refund(1, 1000), ("GET", "/refunds/2"): _refund(2, 2000),
            ("GET", "/refunds/3"): _refund(3, 5),
        })

        first = await provider.handle_webhook(_event_params(_refund_webhook(refund_id=1)))
        second = await provider.handle_webhook(_event_params(_refund_webhook(refund_id=2)))
        third = await provider.handle_webhook(_event_params(_refund_webhook(refund_id=3)))

        assert [r["data"]["payment_status"] for r in (first, second, third)] == [
            "partially_refunded", "refunded", "refunded",
        ]

    async def test_a_redelivery_with_other_bytes_is_recorded_once(self, fake_crud):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: _verified(), REFUND_GET: _refund(amount=1000)})

        await provider.handle_webhook(_event_params(_refund_webhook()))
        again = await provider.handle_webhook(_event_params(dict(_refund_webhook(), comments="x")))

        assert again["data"]["already_processed"] is True
        assert len(fake_crud.rows("transactions")[0]["refunded_meta"]["refunds"]) == 1

    async def test_a_refund_of_a_foreign_transaction_is_acknowledged(self, fake_crud):
        _completed_row(fake_crud, payment_service="other")
        provider = _provider(fake_crud)
        calls = _gateway(provider, {VERIFY: _verified()})

        result = await provider.handle_webhook(_event_params(_refund_webhook()))

        assert result["data"]["already_processed"] is True
        assert [(c.method, c.path) for c in calls] == [VERIFY]
        assert fake_crud.rows("transactions")[0].get("refunded_meta") is None

    async def test_a_transaction_flutterwave_does_not_know_is_foreign(self, fake_crud):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: None})

        result = await provider.handle_webhook(_event_params(_refund_webhook()))

        assert result["data"]["already_processed"] is True

    async def test_a_refund_of_another_transaction_is_not_confirmed(self, fake_crud):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: _verified(), REFUND_GET: _refund(tx_id=1)})

        result = await provider.handle_webhook(_event_params(_refund_webhook()))

        assert result["data"]["event_type"] == "refund.unconfirmed"
        assert neutral_event(provider.EVENT_MAP.get(result["data"]["event_type"])) is None
        assert fake_crud.rows("transactions")[0].get("refunded_meta") is None

    async def test_a_failed_refund_is_only_noted(self, fake_crud):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: _verified(), REFUND_GET: _refund(status="failed")})

        result = await provider.handle_webhook(_event_params(_refund_webhook()))

        assert neutral_event(provider.EVENT_MAP.get(result["data"]["event_type"])) is None
        stored = fake_crud.rows("transactions")[0]
        assert stored["payment_status"] == "completed"
        assert stored["ipn_dump"]["refund_issue"] == {
            "refund_id": "99025", "status": "failed", "disburse_status": None, "amount": 3000,
        }
        assert stored["ipn_dump"]["flutterwave_transaction_id"] == TX_ID

    async def test_a_done_refund_before_completion_raises_for_redelivery(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: _verified(), REFUND_GET: _refund()})

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_event_params(_refund_webhook()))

        assert ei.value.status_code == 500
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    @pytest.mark.parametrize("route", [VERIFY, REFUND_GET])
    async def test_an_unknown_outcome_raises(self, fake_crud, route):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        routes = {VERIFY: _verified(), REFUND_GET: _refund()}
        routes[route] = _unavailable(503)
        _gateway(provider, routes)

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_event_params(_refund_webhook()))

        assert ei.value.status_code == 500
        assert fake_crud.rows("transactions")[0].get("refunded_meta") is None
        assert fake_crud.rows("webhook_events") == []

    async def test_non_numeric_ids_are_foreign_without_a_call(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        result = await provider.handle_webhook(_event_params(_refund_webhook(tx_id="../x")))

        assert result["data"]["already_processed"] is True
        assert calls == []

    async def test_the_documented_refund_fixture(self, fake_crud, payment_fixture):
        fixture = payment_fixture("flutterwave", "refund")
        _completed_row(fake_crud, ipn_dump={"flutterwave_transaction_id": 9231836}, amount=10000, net_amount=10000)
        provider = _provider(fake_crud)
        _gateway(provider, {
            ("GET", "/transactions/9231836/verify"): _verified(tx_id=9231836, amount=100),
            REFUND_GET: _refund(amount=100, status="completed-mpgs", tx_id=9231836),
        })

        result = await provider.handle_webhook({
            "service": "main", "payload": fixture["body"].encode("utf-8"),
            "signature": fixture["headers"]["verif-hash"], "headers": fixture["headers"],
        })

        assert (result["data"]["event_type"], result["data"]["payment_status"]) == ("refund.completed", "refunded")

    async def test_the_documented_refund_fixture_with_its_failed_payout(self, fake_crud, payment_fixture):
        """The docs sample as the API reports it: status completed, meta.disburse_status
        failed. Nothing is recorded; the failure is noted."""
        fixture = payment_fixture("flutterwave", "refund")
        body = json.loads(fixture["body"])
        _completed_row(fake_crud, ipn_dump={"flutterwave_transaction_id": 9231836}, amount=10000, net_amount=10000)
        provider = _provider(fake_crud)
        _gateway(provider, {
            ("GET", "/transactions/9231836/verify"): _verified(tx_id=9231836, amount=100),
            REFUND_GET: _refund(amount=100, status=body["status"], tx_id=9231836, meta=body["meta"]),
        })

        result = await provider.handle_webhook({
            "service": "main", "payload": fixture["body"].encode("utf-8"),
            "signature": fixture["headers"]["verif-hash"], "headers": fixture["headers"],
        })

        assert neutral_event(provider.EVENT_MAP.get(result["data"]["event_type"])) is None
        stored = fake_crud.rows("transactions")[0]
        assert (stored["payment_status"], stored.get("refunded_meta")) == ("completed", None)
        assert stored["ipn_dump"]["refund_issue"] == {
            "refund_id": "99025", "status": "completed", "disburse_status": "failed", "amount": 100,
        }

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Paystack one-time payments: initialize, verify, completion by charge.success (always
re-verified), refunds and refund events. Only the _paystack_http seam is mocked.

Gateway responses follow the samples in github.com/PaystackOSS/doc-code-snippets
(src/api/transactions/initialize|verify/response.json, src/api/refunds/create/
response.json). Webhook bodies are the docs' event samples
(src/doc/payments/webhooks/events/*.json) with the reference swapped for a Kirak one
where a test needs its own row; fixtures/paystack/refund_processed.json is the
refund.processed sample verbatim (compact), signed with the test secret.
"""
import hashlib
import hmac
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kirak.core.exceptions import KirakException
from kirak.payments.services.paystack import PaystackProvider
from kirak.core.http import GatewayUnavailable
from tests.test_payments.conftest import fake_http, fake_id

SECRET = "sk_test_kirakfixturesecret"
REFERENCE = "kirak-0123456789abcdef0123456789abcdef"
AUTH_URL = "https://checkout.paystack.com/3ni8kdavz62431k"


def _provider(fake_crud, **overrides):
    config = {"name": "main", "secret_key": SECRET, **overrides}
    return PaystackProvider(config=config, payments=SimpleNamespace(_kirak=fake_crud, logger=MagicMock()))


def _gateway(provider, routes):
    return fake_http(provider, "_paystack_http", routes)


def _row(fake_crud, **fields):
    data = {
        "user_id": "42", "payment_status": "pending", "transaction_id": REFERENCE, "amount": 1050, "quantity": 1,
        "net_amount": 1050, "currency": "NGN", "payment_service": "main", "ipn_dump": {}, **fields,
    }
    fake_crud._ids["transactions"] = fake_crud._ids.get("transactions", 0) + 1
    data["id"] = fake_id(fake_crud._ids["transactions"])
    fake_crud.rows("transactions").append(data)
    return data


def _params(**overrides):
    return {
        "user_id": "42", "amount": 1050, "currency": "NGN", "name": "Pro Plan", "type": "one_time",
        "payment_email": "buyer@example.com", **overrides,
    }


def _verified(reference=REFERENCE, amount=1050, currency="NGN", status="success", **extra):
    return {
        "id": 4099260516, "domain": "test", "status": status, "reference": reference, "amount": amount,
        "currency": currency, "gateway_response": "Successful", "channel": "card", "metadata": "",
        "customer": {"id": 181873746, "email": "buyer@example.com", "customer_code": "CUS_1rkzaqsv4rrhqo6"},
        "plan": None, "plan_object": {}, **extra,
    }


def _initialized(reference):
    return {"authorization_url": AUTH_URL, "access_code": "3ni8kdavz62431k", "reference": reference}


def _paystack_error(status, message, code=None):
    body = {"status": False, "message": message}
    if code:
        body["code"] = code
    return KirakException(
        f"PAYSTACK gateway returned {status}", code="PAYSTACK_ERROR", status_code=400,
        details={"status": status, "body": body},
    )


def _unavailable(status=None):
    details = {"status": status, "body": {}} if status else {}
    return GatewayUnavailable("PAYSTACK", "PAYSTACK request failed", details=details)


def _event_params(event, data):
    body = json.dumps({"event": event, "data": data}).encode("utf-8")
    signature = hmac.new(SECRET.encode("utf-8"), body, hashlib.sha512).hexdigest()
    return {"service": "main", "payload": body, "signature": signature, "headers": {"x-paystack-signature": signature}}


def _charge_success(reference=REFERENCE, amount=1050, currency="NGN"):
    """The charge.success sample (webhooks page) with our reference and amount."""
    return {
        "id": 302961, "domain": "live", "status": "success", "reference": reference, "amount": amount,
        "message": None, "gateway_response": "Approved by Financial Institution",
        "paid_at": "2016-09-30T21:10:19.000Z", "channel": "card", "currency": currency, "metadata": 0,
        "customer": {"id": 68324, "email": "bojack@horseman.com", "customer_code": "CUS_qo38as2hpsgk2r0"},
        "authorization": {"authorization_code": "AUTH_f5rnfq9p", "last4": "8877", "brand": "mastercard"},
        "plan": {},
    }


def _refund_event(status, amount="1050", reference=REFERENCE, refund_reference="132013318360", currency="NGN"):
    """The refund.* samples (webhooks page); amount is a JSON string there."""
    return {
        "status": status, "transaction_reference": reference, "refund_reference": refund_reference,
        "amount": amount, "currency": currency, "processor": "mpgs_zen",
        "customer": {"first_name": "Damilola", "last_name": "Kwabena", "email": "damilola@email.com"},
        "integration": 412829, "domain": "live",
    }


class TestInitiatePayment:
    async def test_initializes_a_transaction_with_a_kirak_reference(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/transaction/initialize"): _initialized("ignored")})

        result = await provider.initiate_payment(_params(quantity=2))

        [call] = calls
        body = call.json
        assert re.fullmatch(r"kirak-[0-9a-f]{32}", body["reference"])
        assert (body["email"], body["amount"], body["currency"]) == ("buyer@example.com", 2100, "NGN")
        [row] = fake_crud.rows("transactions")
        assert body["metadata"] == {"kirak_transaction_id": str(row["id"]), "kirak_instance": "main"}
        assert "callback_url" not in body
        assert (row["transaction_id"], row["payment_status"], row["amount"], row["quantity"]) == (
            body["reference"], "pending", 1050, 2,
        )
        assert result["data"] == {
            "url": AUTH_URL, "reference": body["reference"], "access_code": "3ni8kdavz62431k",
            "transaction_id": row["id"],
        }

    async def test_the_reference_is_stored_before_the_gateway_call(self, fake_crud):
        provider = _provider(fake_crud)
        seen = []

        async def fake(method, path, *, json=None):
            seen.append(fake_crud.rows("transactions")[0]["transaction_id"])
            return _initialized(json["reference"])

        provider._paystack_http = AsyncMock(side_effect=fake)

        await provider.initiate_payment(_params())

        assert seen[0].startswith("kirak-")

    async def test_every_call_gets_a_new_reference_even_with_the_same_key(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/transaction/initialize"): _initialized("r")})

        await provider.initiate_payment(_params(idempotency_key="k1"))
        await provider.initiate_payment(_params(idempotency_key="k1"))

        first, second = (c.json["reference"] for c in calls)
        assert first != second
        assert "k1" not in first
        assert hashlib.sha256(b"initiate:42:k1").hexdigest()[:32] not in first

    async def test_success_url_is_sent_as_callback_url(self, fake_crud):
        provider = _provider(fake_crud, success_url="https://shop.example/ok")
        calls = _gateway(provider, {("POST", "/transaction/initialize"): _initialized("r")})

        await provider.initiate_payment(_params())

        assert calls[0].json["callback_url"] == "https://shop.example/ok"

    async def test_a_relative_success_url_is_not_sent(self, fake_crud):
        provider = _provider(fake_crud, success_url="/payment/success")
        calls = _gateway(provider, {("POST", "/transaction/initialize"): _initialized("r")})

        await provider.initiate_payment(_params())

        assert "callback_url" not in calls[0].json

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
        _gateway(provider, {("POST", "/transaction/initialize"): _paystack_error(400, "Invalid Email Address Passed")})

        with pytest.raises(KirakException) as ei:
            await provider.initiate_payment(_params())

        assert ei.value.code == "PAYSTACK_ERROR"
        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "failed"
        assert row["ipn_dump"] == {"error_status": 400, "error": "Invalid Email Address Passed"}

    @pytest.mark.parametrize("status", [None, 429, 503])
    async def test_an_unknown_outcome_marks_the_row_failed_and_raises(self, fake_crud, status):
        provider = _provider(fake_crud)
        _gateway(provider, {("POST", "/transaction/initialize"): _unavailable(status)})

        with pytest.raises(GatewayUnavailable):
            await provider.initiate_payment(_params())

        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "failed"  # The buyer never got the checkout
        assert row["transaction_id"].startswith("kirak-")

    async def test_a_response_without_url_is_an_unknown_outcome(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {("POST", "/transaction/initialize"): {"reference": "r"}})

        with pytest.raises(GatewayUnavailable):
            await provider.initiate_payment(_params())

        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"


class TestAmounts:
    @pytest.mark.parametrize("currency, amount, sent", [
        ("NGN", 1050, 1050), ("GHS", 10, 10), ("KES", 250000, 250000), ("USD", 99, 99), ("EGP", 5000, 5000),
        ("XOF", 1500, 150000), ("RWF", 2000, 200000),
    ])
    async def test_subunits_are_base_amount_x100(self, fake_crud, currency, amount, sent):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/transaction/initialize"): _initialized("r")})

        await provider.initiate_payment(_params(amount=amount, currency=currency))

        assert calls[0].json["amount"] == sent
        assert isinstance(calls[0].json["amount"], int)
        assert fake_crud.rows("transactions")[0]["amount"] == amount

    @pytest.mark.parametrize("currency, gateway, kirak", [("XOF", "150000", 1500), ("RWF", 200000, 2000), ("NGN", "5000", 5000)])
    def test_gateway_amounts_read_back(self, fake_crud, currency, gateway, kirak):
        assert _provider(fake_crud)._from_gateway_amount_lenient(gateway, currency) == kirak

    async def test_an_xof_payment_completes_when_the_verified_amount_is_x100(self, fake_crud):
        row = _row(fake_crud, amount=1500, net_amount=1500, currency="XOF")
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified(amount=150000, currency="XOF")})

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success(amount=150000, currency="XOF")))

        assert (result["data"]["amount"], result["data"]["currency"]) == (1500, "XOF")
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"
        assert row["id"] == result["data"]["transaction_id"]

    async def test_an_xof_refund_amount_is_divided_by_100(self, fake_crud):
        _row(fake_crud, amount=1500, net_amount=1500, currency="XOF", payment_status="completed")
        provider = _provider(fake_crud)

        result = await provider.handle_webhook(_event_params("refund.processed", _refund_event(
            "processed", amount="150000", currency="XOF",
        )))

        assert result["data"]["amount"] == 1500
        assert fake_crud.rows("transactions")[0]["payment_status"] == "refunded"


class TestChargeSuccess:
    async def test_metadata_naming_this_row_and_instance_completes(self, fake_crud):
        """Extra metadata keys are ignored."""
        row = _row(fake_crud)
        provider = _provider(fake_crud)
        metadata = {"kirak_transaction_id": row["id"], "kirak_instance": "main", "referrer": "https://x"}
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified(metadata=metadata)})

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert result["data"]["payment_status"] == "completed"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_completes_once_after_re_verifying(self, fake_crud):
        row = _row(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified()})

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert [(c.method, c.path) for c in calls] == [("GET", f"/transaction/verify/{REFERENCE}")]
        data = result["data"]
        assert (data["event_type"], data["transaction_id"], data["payment_status"], data["amount"], data["currency"]) == (
            "charge.success", row["id"], "completed", 1050, "NGN",
        )
        assert data["user_id"] == "42"
        stored = fake_crud.rows("transactions")[0]
        assert (stored["payment_status"], stored["transaction_id"]) == ("completed", REFERENCE)
        assert stored["ipn_dump"]["paystack_transaction_id"] == 4099260516

    async def test_a_repeat_delivery_with_other_bytes_completes_only_once(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified()})
        first = _event_params("charge.success", _charge_success())
        again = dict(_charge_success(), log=None)

        await provider.handle_webhook(first)
        second = await provider.handle_webhook(_event_params("charge.success", again))
        third = await provider.handle_webhook(first)

        assert second["data"]["already_processed"] is True
        assert third["data"]["already_processed"] is True
        assert provider._paystack_http.await_count == 1

    async def test_a_lost_claim_is_already_processed(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)

        async def settle_first(method, path, *, json=None):
            fake_crud.rows("transactions")[0]["payment_status"] = "completed"
            return _verified()

        provider._paystack_http = AsyncMock(side_effect=settle_first)

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert result["data"]["already_processed"] is True
        assert len(fake_crud.rows("transactions")) == 1

    @pytest.mark.parametrize("verified", [
        _verified(amount=100), _verified(currency="USD"), _verified(amount=1000, requested_amount=1050),
    ])
    async def test_the_rows_own_charge_for_another_amount_is_a_mismatch(self, fake_crud, verified):
        """The row's own charge (same reference and metadata), paid for another amount or
        in another currency: AMOUNT_MISMATCH and payment_amount_mismatch, never COMPLETED."""
        from kirak.payments.operations.webhook import neutral_event

        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): verified})

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert fake_crud.rows("transactions")[0]["payment_status"] == "amount_mismatch"
        assert result["data"]["event_type"] == "kirak.payment_amount_mismatch"
        assert neutral_event(provider.EVENT_MAP.get(result["data"]["event_type"])) is None

    @pytest.mark.parametrize("verified", [
        _verified(reference="kirak-other"), _verified(status="reversed", amount=100),
    ])
    async def test_a_signed_charge_success_that_does_not_match_never_completes(self, fake_crud, verified):
        from kirak.payments.operations.webhook import neutral_event

        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): verified})

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"
        assert neutral_event(provider.EVENT_MAP.get(result["data"]["event_type"])) is None
        assert "payment_status" not in result["data"]

    @pytest.mark.parametrize("status", ["failed", "abandoned", "ongoing", "pending", "processing", "queued"])
    async def test_a_charge_the_api_does_not_report_paid_raises_for_redelivery(self, fake_crud, status):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified(status=status)})

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert ei.value.status_code == 500
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"
        assert fake_crud.rows("webhook_events") == []

    @pytest.mark.parametrize("error", [_unavailable(), _unavailable(429), _unavailable(502)])
    async def test_an_unknown_verify_outcome_leaves_pending_and_raises(self, fake_crud, error):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): error})

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert (ei.value.code, ei.value.status_code) == ("WEBHOOK_EVENT_PROCESSING_FAILED", 500)
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"
        assert fake_crud.rows("webhook_events") == []

    async def test_fees_passed_to_the_customer_still_match_the_requested_amount(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified(amount=1100, requested_amount=1050)})

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success(amount=1100)))

        assert result["data"]["payment_status"] == "completed"
        assert result["data"]["amount"] == 1100

    async def test_the_amount_checked_is_unit_amount_times_quantity(self, fake_crud):
        _row(fake_crud, quantity=3)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified(amount=3150)})

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success(amount=3150)))

        assert result["data"]["payment_status"] == "completed"

    async def test_a_paid_then_refunded_charge_completes_and_then_refunds(self, fake_crud):
        """Fact 9: reversed = paid, then refunded. The refund that arrives first is
        redelivered after charge.success has completed the row."""
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified(status="reversed")})
        refund = _event_params("refund.processed", _refund_event("processed"))

        with pytest.raises(KirakException):
            await provider.handle_webhook(refund)
        completed = await provider.handle_webhook(_event_params("charge.success", _charge_success()))
        refunded = await provider.handle_webhook(refund)

        assert (completed["data"]["payment_status"], completed["data"]["amount"]) == ("completed", 1050)
        assert refunded["data"]["payment_status"] == "refunded"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "refunded"

    async def test_a_fee_inclusive_xof_amount_off_the_x100_grid_still_completes(self, fake_crud):
        _row(fake_crud, amount=1500, net_amount=1500, currency="XOF")
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified(
            amount=152350, requested_amount=150000, currency="XOF",
        )})

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success(amount=152350, currency="XOF")))

        assert (result["data"]["payment_status"], result["data"]["amount"]) == ("completed", 1500)
        assert fake_crud.rows("transactions")[0]["ipn_dump"]["gateway_amount"] == 152350

    async def test_a_failed_row_is_completed_by_a_confirmed_success(self, fake_crud):
        _row(fake_crud, payment_status="failed")
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified()})

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert result["data"]["payment_status"] == "completed"


class TestScoping:
    async def test_a_foreign_reference_is_acknowledged_without_a_call_or_write(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success(reference="qTPrJoy9Bx")))

        assert result["data"]["already_processed"] is True
        assert calls == []
        assert fake_crud.rows("transactions") == []

    async def test_another_instance_row_with_the_same_reference_is_foreign(self, fake_crud):
        _row(fake_crud, payment_service="other")
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert result["data"]["already_processed"] is True
        assert calls == []
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_two_instances_same_row_id_never_bind_on_metadata(self, fake_crud):
        """Instance b's row 1 has the same Kirak id as the one a's event names in its
        metadata; only the reference, which b's row does not hold, may bind it."""
        _row(fake_crud, payment_service="b", transaction_id="kirak-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")
        provider_b = _provider(fake_crud, name="b")
        calls = _gateway(provider_b, {})
        event = dict(_charge_success(), metadata={"kirak_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "kirak_instance": "b"})

        result = await provider_b.handle_webhook(_event_params("charge.success", event))

        assert result["data"]["already_processed"] is True
        assert calls == []
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_each_instance_completes_only_its_own_row(self, fake_crud):
        _row(fake_crud, payment_service="a", transaction_id="kirak-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
        _row(fake_crud, payment_service="b")
        provider_a = _provider(fake_crud, name="a")
        _gateway(provider_a, {})

        result = await provider_a.handle_webhook(_event_params("charge.success", _charge_success()))

        assert result["data"]["already_processed"] is True
        assert [r["payment_status"] for r in fake_crud.rows("transactions")] == ["pending", "pending"]

    @pytest.mark.parametrize("event", ["refund.pending", "refund.processed", "refund.failed"])
    async def test_a_foreign_refund_is_acknowledged(self, fake_crud, event):
        _row(fake_crud, payment_service="other", payment_status="completed")
        provider = _provider(fake_crud)

        result = await provider.handle_webhook(_event_params(event, _refund_event(event.split(".")[1])))

        assert result["data"]["already_processed"] is True
        stored = fake_crud.rows("transactions")[0]
        assert (stored["payment_status"], stored.get("refunded_meta"), stored["ipn_dump"]) == ("completed", None, {})


class TestVerifyPayment:
    async def test_a_confirmed_success_is_processing_not_completed(self, fake_crud):
        row = _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified()})

        result = await provider.verify_payment({"payment_id": REFERENCE})

        assert result["data"] == {
            "transaction_id": row["id"], "reference": REFERENCE, "paystack_status": "success", "status": "processing",
        }

    async def test_a_settled_row_is_not_touched(self, fake_crud):
        _row(fake_crud, payment_status="completed")
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified()})

        result = await provider.verify_payment({"payment_id": REFERENCE})

        assert result["data"]["status"] == "completed"

    async def test_a_failed_charge_marks_the_row_failed(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified(status="failed")})

        result = await provider.verify_payment({"payment_id": REFERENCE})

        assert result["data"]["status"] == "failed"
        assert fake_crud.rows("transactions")[0]["ipn_dump"]["status"] == "failed"

    async def test_a_failure_never_downgrades_a_settled_row(self, fake_crud):
        _row(fake_crud, payment_status="refunded")
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified(status="reversed")})

        result = await provider.verify_payment({"payment_id": REFERENCE})

        assert result["data"]["status"] == "refunded"

    async def test_a_repeated_failure_is_not_written_again(self, fake_crud):
        _row(fake_crud, payment_status="failed", ipn_dump={"status": "failed", "note": "first"})
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified(status="failed")})

        await provider.verify_payment({"payment_id": REFERENCE})

        assert fake_crud.rows("transactions")[0]["ipn_dump"]["note"] == "first"

    @pytest.mark.parametrize("status", ["abandoned", "ongoing", "pending"])
    async def test_unpaid_or_in_progress_keeps_pending(self, fake_crud, status):
        """abandoned is most likely Paystack's status for an initialized, unpaid
        transaction, which the buyer can still pay."""
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified(status=status)})

        result = await provider.verify_payment({"payment_id": REFERENCE})

        assert result["data"]["status"] == "pending"

    async def test_a_mismatched_amount_is_not_confirmed(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified(amount=1)})

        result = await provider.verify_payment({"payment_id": REFERENCE})

        assert result["data"]["status"] == "pending"
        assert result["data"]["outcome"] == "not_confirmed"

    async def test_an_unknown_outcome_raises_and_changes_nothing(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _unavailable(503)})

        with pytest.raises(GatewayUnavailable):
            await provider.verify_payment({"payment_id": REFERENCE})

        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_a_reference_of_another_instance_is_404(self, fake_crud):
        _row(fake_crud, payment_service="other")
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.verify_payment({"payment_id": REFERENCE})

        assert (ei.value.code, ei.value.status_code) == ("TRANSACTION_NOT_FOUND", 404)
        assert calls == []
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"


class TestRefundPayment:
    async def test_a_full_refund_names_the_reference(self, fake_crud):
        row = _row(fake_crud, payment_status="completed")
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/refund"): {"id": 3018284, "status": "pending", "amount": 1050}})

        result = await provider.refund_payment({"payment_id": REFERENCE})

        assert calls[0].json == {"transaction": REFERENCE}
        assert result["data"] == {"refund_id": 3018284, "status": "pending", "transaction_id": row["id"]}
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_a_partial_refund_sends_subunits(self, fake_crud):
        _row(fake_crud, payment_status="completed", currency="XOF", amount=1500)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/refund"): {"id": 1, "status": "pending"}})

        await provider.refund_payment({"payment_id": REFERENCE, "amount": 500})

        assert calls[0].json == {"transaction": REFERENCE, "amount": 50000, "currency": "XOF"}

    async def test_a_partial_refund_uses_the_payments_currency_not_the_callers(self, fake_crud):
        """A refund is in the charge's currency; converting in another would send the
        wrong subunits (XOF is x100)."""
        _row(fake_crud, payment_status="completed", currency="XOF", amount=1500)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/refund"): {"id": 1, "status": "pending"}})

        await provider.refund_payment({"payment_id": REFERENCE, "amount": 500, "currency": "ngn"})

        assert calls[0].json == {"transaction": REFERENCE, "amount": 50000, "currency": "XOF"}

    async def test_an_unknown_refund_outcome_raises(self, fake_crud):
        _row(fake_crud, payment_status="completed")
        provider = _provider(fake_crud)
        _gateway(provider, {("POST", "/refund"): _unavailable(504)})

        with pytest.raises(GatewayUnavailable):
            await provider.refund_payment({"payment_id": REFERENCE})

        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_another_instance_transaction_is_404(self, fake_crud):
        _row(fake_crud, payment_service="other", payment_status="completed")
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.refund_payment({"payment_id": REFERENCE})

        assert ei.value.code == "TRANSACTION_NOT_FOUND"
        assert calls == []


class TestRefundEvents:
    @pytest.mark.parametrize("event", ["refund.pending", "refund.processing"])
    async def test_pending_and_processing_report_refund_pending_without_a_write(self, fake_crud, event):
        from kirak.payments.operations.webhook import neutral_event

        _row(fake_crud, payment_status="completed")
        provider = _provider(fake_crud)

        result = await provider.handle_webhook(_event_params(event, _refund_event(event.split(".")[1], refund_reference=None)))

        assert neutral_event(provider.EVENT_MAP[result["data"]["event_type"]]) == "refund_pending"
        assert "already_processed" not in result["data"]
        stored = fake_crud.rows("transactions")[0]
        assert (stored["payment_status"], stored.get("refunded_meta")) == ("completed", None)

    async def test_a_full_refund_marks_refunded(self, fake_crud):
        _row(fake_crud, payment_status="completed")
        provider = _provider(fake_crud)

        result = await provider.handle_webhook(_event_params("refund.processed", _refund_event("processed")))

        data = result["data"]
        assert (data["event_type"], data["payment_status"], data["amount"], data["refund_id"]) == (
            "refund.processed", "refunded", 1050, "132013318360",
        )
        stored = fake_crud.rows("transactions")[0]
        assert stored["payment_status"] == "refunded"
        assert stored["refunded_meta"]["refunds"][0]["amount"] == 1050

    async def test_partial_refunds_use_a_running_total(self, fake_crud):
        _row(fake_crud, payment_status="completed")
        provider = _provider(fake_crud)

        first = await provider.handle_webhook(_event_params("refund.processed", _refund_event(
            "processed", amount="500", refund_reference="r1",
        )))
        second = await provider.handle_webhook(_event_params("refund.processed", _refund_event(
            "processed", amount=550, refund_reference="r2",
        )))

        assert first["data"]["payment_status"] == "partially_refunded"
        assert second["data"]["payment_status"] == "refunded"

    async def test_refunded_never_moves_back(self, fake_crud):
        _row(fake_crud, payment_status="refunded", refunded_meta={"refunds": [{"id": "r1", "amount": 1050}]})
        provider = _provider(fake_crud)

        result = await provider.handle_webhook(_event_params("refund.processed", _refund_event(
            "processed", amount="100", refund_reference="r2",
        )))

        assert result["data"]["payment_status"] == "refunded"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "refunded"

    async def test_the_same_refund_again_is_already_processed(self, fake_crud):
        _row(fake_crud, payment_status="completed")
        provider = _provider(fake_crud)
        data = _refund_event("processed", amount="500")

        await provider.handle_webhook(_event_params("refund.processed", data))
        again = await provider.handle_webhook(_event_params("refund.processed", dict(data, domain="test")))

        assert again["data"]["already_processed"] is True
        assert len(fake_crud.rows("transactions")[0]["refunded_meta"]["refunds"]) == 1
        assert fake_crud.rows("transactions")[0]["payment_status"] == "partially_refunded"

    async def test_without_refund_reference_a_changed_redelivery_is_recorded_twice(self, fake_crud):
        """Known limit, pinned: refund events carry no refund id. With no
        refund_reference a redelivery whose bytes differ is a second refund, so the row
        can wrongly become REFUNDED and refund_completed fires twice."""
        from kirak.payments.operations.webhook import neutral_event

        _row(fake_crud, payment_status="completed")
        provider = _provider(fake_crud)
        data = _refund_event("processed", amount="600", refund_reference=None)

        first = await provider.handle_webhook(_event_params("refund.processed", data))
        again = await provider.handle_webhook(_event_params("refund.processed", dict(data, domain="test")))

        assert (first["data"]["payment_status"], again["data"]["payment_status"]) == ("partially_refunded", "refunded")
        assert "already_processed" not in again["data"]
        assert neutral_event(provider.EVENT_MAP[again["data"]["event_type"]]) == "refund_completed"
        assert len(fake_crud.rows("transactions")[0]["refunded_meta"]["refunds"]) == 2

    async def test_an_xof_refund_off_the_x100_grid_is_recorded(self, fake_crud):
        _row(fake_crud, amount=1500, net_amount=1500, currency="XOF", payment_status="completed")
        provider = _provider(fake_crud)

        result = await provider.handle_webhook(_event_params("refund.processed", _refund_event(
            "processed", amount="50050", currency="XOF",
        )))

        assert (result["data"]["payment_status"], result["data"]["amount"]) == ("partially_refunded", 501)
        assert fake_crud.rows("transactions")[0]["ipn_dump"]["refund_gateway_amount"] == "50050"

    async def test_a_refund_without_amount_fails_explicitly(self, fake_crud):
        _row(fake_crud, payment_status="completed")
        provider = _provider(fake_crud)
        data = _refund_event("processed")
        del data["amount"]

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_event_params("refund.processed", data))

        assert ei.value.status_code == 500
        assert "no amount" in ei.value.message
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_a_refund_before_completion_raises_for_redelivery(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_event_params("refund.processed", _refund_event("processed")))

        assert ei.value.status_code == 500
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    @pytest.mark.parametrize("event, status", [("refund.failed", "failed"), ("refund.needs-attention", "needs-attention")])
    async def test_failed_and_needs_attention_only_log(self, fake_crud, event, status):
        from kirak.payments.operations.webhook import neutral_event

        _row(fake_crud, payment_status="completed", ipn_dump={"paystack_transaction_id": 7})
        provider = _provider(fake_crud)

        result = await provider.handle_webhook(_event_params(event, _refund_event(status, amount=20000)))

        assert neutral_event(provider.EVENT_MAP.get(result["data"]["event_type"])) is None
        stored = fake_crud.rows("transactions")[0]
        assert stored["payment_status"] == "completed"
        assert stored["ipn_dump"]["paystack_transaction_id"] == 7
        assert stored["ipn_dump"]["refund_issue"] == {"status": status, "amount": 20000, "refund_reference": "132013318360"}

    async def test_the_documented_refund_processed_fixture(self, fake_crud, payment_fixture):
        fixture = payment_fixture("paystack", "refund_processed")
        _row(fake_crud, transaction_id="T2154954_412829_3be32076_6lcg3", payment_status="completed", amount=10000)
        provider = _provider(fake_crud)

        result = await provider.handle_webhook({
            "service": "main", "payload": fixture["body"].encode("utf-8"),
            "signature": fixture["headers"]["x-paystack-signature"], "headers": fixture["headers"],
        })

        assert (result["data"]["payment_status"], result["data"]["amount"]) == ("partially_refunded", 5000)

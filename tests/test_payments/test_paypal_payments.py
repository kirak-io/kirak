# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""PayPal one-time payments: order creation, capture (webhook and verify), completion,
refunds. Only the _paypal_http seam is mocked.

Gateway responses and webhook resources below follow the field paths in the PayPal
Orders v2 / Payments v2 OpenAPI specs (developer.paypal.com/api/rest/). The one
recorded webhook, fixtures/paypal/payment_capture_completed.json, is PayPal's own
documentation example; the tests that need a Kirak custom_id add it to that body.
"""
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kirak.core.exceptions import KirakException
from kirak.payments.services.paypal import PayPalProvider
from kirak.core.http import GatewayUnavailable
from tests.test_payments.conftest import fake_http, fake_id

ORDER_ID = "5O190127TN364715T"
CAPTURE_ID = "3C679366HH908993F"
REFUND_ID = "1JU08902781691411"
PAYER_ACTION_URL = f"https://www.sandbox.paypal.com/checkoutnow?token={ORDER_ID}"
CAPTURE_REQUEST_ID = f"kirak-capture-{ORDER_ID}"


def _scoped_request_id(operation, user_id, key):
    return "kirak-" + hashlib.sha256(f"{operation}:{user_id}:{key}".encode("utf-8")).hexdigest()


def _provider(fake_crud, **overrides):
    config = {
        "name": "main", "client_id": "cid", "client_secret": "csecret", "webhook_id": "WH",
        "success_url": "https://shop.example/ok", "cancel_url": "https://shop.example/cancel", **overrides,
    }
    payments = SimpleNamespace(_kirak=fake_crud, logger=MagicMock())
    return PayPalProvider(config=config, payments=payments)


def _gateway(provider, routes):
    return fake_http(provider, "_paypal_http", routes)


def _created_order(rel="payer-action"):
    return {
        "id": ORDER_ID, "status": "PAYER_ACTION_REQUIRED",
        "links": [
            {"href": f"https://api.sandbox.paypal.com/v2/checkout/orders/{ORDER_ID}", "rel": "self", "method": "GET"},
            {"href": PAYER_ACTION_URL, "rel": rel, "method": "GET"},
        ],
    }


def _captured_order(db_tid, value="10.50", currency="USD", status="COMPLETED"):
    return {
        "id": ORDER_ID, "status": "COMPLETED",
        "purchase_units": [{
            "reference_id": "default", "custom_id": str(db_tid),
            "payments": {"captures": [{
                "id": CAPTURE_ID, "status": status, "custom_id": str(db_tid),
                "amount": {"currency_code": currency, "value": value},
            }]},
        }],
    }


def _approved_order(db_tid):
    return {"id": ORDER_ID, "status": "APPROVED", "purchase_units": [{"reference_id": "default", "custom_id": str(db_tid)}]}


def _paypal_error(status, issue):
    return KirakException(
        f"PAYPAL gateway returned {status}", code="PAYPAL_ERROR", status_code=400,
        details={"status": status, "body": {"name": "UNPROCESSABLE_ENTITY", "details": [{"issue": issue}]}},
    )


def _rate_limited():
    """What http.request_json raises for a 429: the call was not processed, outcome unknown."""
    return GatewayUnavailable(
        "PAYPAL", "PAYPAL gateway returned 429", details={"status": 429, "body": {"name": "RATE_LIMIT_REACHED"}},
    )


def _row(fake_crud, **fields):
    data = {
        "user_id": "42", "payment_status": "pending", "transaction_id": ORDER_ID, "amount": 1050,
        "net_amount": 1050, "currency": "USD", "payment_service": "main", "ipn_dump": {}, **fields,
    }
    fake_crud._ids["transactions"] = fake_crud._ids.get("transactions", 0) + 1
    data["id"] = fake_id(fake_crud._ids["transactions"])
    fake_crud.rows("transactions").append(data)
    return data


def _params(**overrides):
    return {"user_id": "42", "amount": 1050, "currency": "USD", "name": "Pro Plan", "type": "one_time", **overrides}


def _capture_resource(db_tid, value="10.50", currency="USD", status="COMPLETED"):
    return {
        "id": CAPTURE_ID, "status": status, "custom_id": str(db_tid),
        "amount": {"currency_code": currency, "value": value},
        "supplementary_data": {"related_ids": {"order_id": ORDER_ID}},
    }


def _refund_resource(
    value="10.50", total="10.50", currency="USD", custom_id=None, status="COMPLETED", refund_id=REFUND_ID,
):
    resource = {
        "id": refund_id, "status": status,
        "amount": {"currency_code": currency, "value": value},
        "links": [
            {"href": f"https://api.sandbox.paypal.com/v2/payments/refunds/{refund_id}", "rel": "self", "method": "GET"},
            {"href": f"https://api.sandbox.paypal.com/v2/payments/captures/{CAPTURE_ID}", "rel": "up", "method": "GET"},
        ],
    }
    if total is not None:
        resource["seller_payable_breakdown"] = {"total_refunded_amount": {"currency_code": currency, "value": total}}
    if custom_id is not None:
        resource["custom_id"] = custom_id
    return resource


def _event(event_type, resource, event_id="WH-1"):
    return {"id": event_id, "event_type": event_type, "resource": resource}


def _neutral(provider, result):
    """The event after_webhook would see for a handler result dispatched from event_type."""
    from kirak.payments.operations.webhook import neutral_event

    if result.get("already_processed"):
        return None
    return neutral_event(provider.EVENT_MAP.get(result.get("event_type", "")))


class TestInitiatePayment:
    async def test_creates_a_capture_order_and_returns_the_payer_action_link(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/v2/checkout/orders"): _created_order()})

        result = await provider.initiate_payment(_params())

        [row] = fake_crud.rows("transactions")
        assert result["data"] == {
            "url": PAYER_ACTION_URL, "order_id": ORDER_ID, "transaction_id": row["id"],
            "reference": row["payment_meta"]["kirak_ref"],
        }
        [call] = calls
        assert call.json == {
            "intent": "CAPTURE",
            "purchase_units": [{
                "amount": {"currency_code": "USD", "value": "10.50"},
                # The row's random reference, so another Kirak database's row with this
                # id is never mistaken for it.
                "custom_id": f"{row['id']}:{row['payment_meta']['kirak_ref']}",
            }],
            "payment_source": {"paypal": {"experience_context": {
                "return_url": "https://shop.example/ok", "cancel_url": "https://shop.example/cancel",
            }}},
        }
        assert row["transaction_id"] == ORDER_ID
        assert row["payment_status"] == "pending"
        assert row["payment_service"] == "main"

    async def test_currency_and_minor_amount_are_stored(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {("POST", "/v2/checkout/orders"): _created_order()})

        await provider.initiate_payment(_params(amount=1000, currency="JPY"))

        [row] = fake_crud.rows("transactions")
        assert (row["amount"], row["net_amount"], row["currency"]) == (1000, 1000, "JPY")

    @pytest.mark.parametrize("amount, currency, value", [
        (1050, "USD", "10.50"),
        (1000, "JPY", "1000"),
        (1234500, "HUF", "12345"),
        (5, "USD", "0.05"),
    ])
    async def test_order_amount_is_a_major_unit_string(self, fake_crud, amount, currency, value):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/v2/checkout/orders"): _created_order()})

        await provider.initiate_payment(_params(amount=amount, currency=currency))

        assert calls[0].json["purchase_units"][0]["amount"] == {"currency_code": currency, "value": value}

    async def test_quantity_charges_amount_times_quantity(self, fake_crud):
        """amount is the unit price, as with Stripe: the order total is amount x quantity."""
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/v2/checkout/orders"): _created_order()})

        await provider.initiate_payment(_params(amount=1050, quantity=3))

        assert calls[0].json["purchase_units"][0]["amount"] == {"currency_code": "USD", "value": "31.50"}
        [row] = fake_crud.rows("transactions")
        assert (row["amount"], row["quantity"]) == (1050, 3)

    async def test_huf_with_filler_is_not_representable_and_nothing_is_saved(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.initiate_payment(_params(amount=12345, currency="HUF"))

        assert ei.value.code == "AMOUNT_NOT_REPRESENTABLE"
        assert calls == []
        assert fake_crud.rows("transactions") == []

    async def test_falls_back_to_the_approve_link(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {("POST", "/v2/checkout/orders"): _created_order(rel="approve")})

        result = await provider.initiate_payment(_params())

        assert result["data"]["url"] == PAYER_ACTION_URL

    async def test_idempotency_key_is_sent_as_a_scoped_paypal_request_id(self, fake_crud):
        """Kirak keys go up to 200 chars and are per user; PayPal's header is at most 108
        chars and per account, so a hash of the operation, user_id and key is sent."""
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/v2/checkout/orders"): _created_order()})

        await provider.initiate_payment(_params(idempotency_key="order-42-a" + "x" * 190))

        request_id = calls[0].headers["PayPal-Request-Id"]
        assert request_id == _scoped_request_id("initiate", "42", "order-42-a" + "x" * 190)
        assert len(request_id) <= 108

    async def test_the_order_id_is_stored_even_without_an_approval_link(self, fake_crud):
        provider = _provider(fake_crud)
        order = _created_order()
        order["links"] = order["links"][:1]
        _gateway(provider, {("POST", "/v2/checkout/orders"): order})

        with pytest.raises(KirakException):
            await provider.initiate_payment(_params())

        assert fake_crud.rows("transactions")[0]["transaction_id"] == ORDER_ID

    async def test_no_request_id_without_an_idempotency_key(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/v2/checkout/orders"): _created_order()})

        await provider.initiate_payment(_params())

        assert not calls[0].headers

    async def test_a_rejected_order_marks_the_row_failed(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {("POST", "/v2/checkout/orders"): _paypal_error(422, "CURRENCY_NOT_SUPPORTED")})

        with pytest.raises(KirakException) as ei:
            await provider.initiate_payment(_params())

        assert ei.value.code == "PAYPAL_ERROR"
        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "failed"

    @pytest.mark.parametrize("error", [
        GatewayUnavailable("PAYPAL", "timed out"),
        _rate_limited(),
    ])
    async def test_an_unknown_outcome_marks_the_row_failed(self, fake_crud, error):
        """The buyer never got the approval link, so nothing can be paid on this row."""
        provider = _provider(fake_crud)
        _gateway(provider, {("POST", "/v2/checkout/orders"): error})

        with pytest.raises(GatewayUnavailable):
            await provider.initiate_payment(_params())

        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "failed"


class TestCapture:
    async def test_order_approved_webhook_captures_and_writes_processing(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud)
        calls = _gateway(provider, {
            ("POST", f"/v2/checkout/orders/{ORDER_ID}/capture"): _captured_order(row["id"]),
        })

        result = await provider._dispatch_event(_event("CHECKOUT.ORDER.APPROVED", _approved_order(row["id"])))

        assert result["success"] is True
        [call] = calls
        assert call.headers == {"PayPal-Request-Id": CAPTURE_REQUEST_ID}
        assert row["payment_status"] == "processing"
        assert row["ipn_dump"]["capture_id"] == CAPTURE_ID
        assert row["transaction_id"] == ORDER_ID

    async def test_capture_from_both_paths_is_idempotent(self, fake_crud):
        """The webhook and verify_payment both capture with the same request id; PayPal
        replays the stored result, and the completion still happens only once."""
        provider = _provider(fake_crud)
        row = _row(fake_crud)
        capture_path = f"/v2/checkout/orders/{ORDER_ID}/capture"
        calls = _gateway(provider, {
            ("POST", capture_path): _captured_order(row["id"]),
            ("GET", f"/v2/checkout/orders/{ORDER_ID}"): _approved_order(row["id"]),
        })

        await provider._dispatch_event(_event("CHECKOUT.ORDER.APPROVED", _approved_order(row["id"])))
        verified = await provider.verify_payment({"payment_id": ORDER_ID})
        first = await provider._dispatch_event(_event("PAYMENT.CAPTURE.COMPLETED", _capture_resource(row["id"])))
        second = await provider._dispatch_event(_event("PAYMENT.CAPTURE.COMPLETED", _capture_resource(row["id"]), "WH-2"))

        request_ids = [c.headers["PayPal-Request-Id"] for c in calls if c.path == capture_path]
        assert request_ids == [CAPTURE_REQUEST_ID] * 2
        assert verified["data"]["status"] == "processing"
        assert "already_processed" not in first
        assert second["already_processed"] is True
        assert row["payment_status"] == "completed"

    async def test_order_already_captured_reads_the_order_and_continues(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud)
        calls = _gateway(provider, {
            ("POST", f"/v2/checkout/orders/{ORDER_ID}/capture"): _paypal_error(422, "ORDER_ALREADY_CAPTURED"),
            ("GET", f"/v2/checkout/orders/{ORDER_ID}"): _captured_order(row["id"]),
        })

        result = await provider._dispatch_event(_event("CHECKOUT.ORDER.APPROVED", _approved_order(row["id"])))

        assert result["success"] is True
        assert [c.method for c in calls] == ["POST", "GET"]
        assert row["payment_status"] == "processing"
        assert row["ipn_dump"]["capture_id"] == CAPTURE_ID

    async def test_a_declined_capture_marks_the_row_failed(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud)
        _gateway(provider, {
            ("POST", f"/v2/checkout/orders/{ORDER_ID}/capture"): _paypal_error(422, "INSTRUMENT_DECLINED"),
        })

        result = await provider._dispatch_event(_event("CHECKOUT.ORDER.APPROVED", _approved_order(row["id"])))

        assert result["success"] is True
        assert row["payment_status"] == "failed"
        assert row["ipn_dump"]["issue"] == "INSTRUMENT_DECLINED"
        # No capture exists, so no PAYMENT.CAPTURE.DECLINED follows: this webhook reports it.
        assert result["payment_status"] == "failed"
        assert _neutral(provider, result) == "payment_failed"

    async def test_a_refused_capture_leaves_a_completed_row_alone(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud, payment_status="completed", transaction_id=CAPTURE_ID)
        _gateway(provider, {
            ("POST", f"/v2/checkout/orders/{ORDER_ID}/capture"): _paypal_error(422, "INSTRUMENT_DECLINED"),
        })

        order, failed = await provider._capture(ORDER_ID, row["id"])

        assert (order, failed) == (None, False)
        assert row["payment_status"] == "completed"

    async def test_a_rate_limited_capture_is_an_unknown_outcome(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud)
        _gateway(provider, {
            ("POST", f"/v2/checkout/orders/{ORDER_ID}/capture"): _rate_limited(),
        })

        result = await provider._dispatch_event(_event("CHECKOUT.ORDER.APPROVED", _approved_order(row["id"])))

        assert result["success"] is False
        assert row["payment_status"] == "pending"

    async def test_a_rate_limited_already_captured_read_is_an_unknown_outcome(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud)
        _gateway(provider, {
            ("POST", f"/v2/checkout/orders/{ORDER_ID}/capture"): _paypal_error(422, "ORDER_ALREADY_CAPTURED"),
            ("GET", f"/v2/checkout/orders/{ORDER_ID}"): _rate_limited(),
        })

        with pytest.raises(GatewayUnavailable):
            await provider._capture(ORDER_ID, row["id"])

        assert row["payment_status"] == "pending"

    async def test_a_replayed_capture_does_not_undo_a_decline(self, fake_crud):
        """The DECLINED webhook wrote FAILED for this capture; verify then gets PayPal's
        stored capture response back (same request id) and must not write PROCESSING."""
        provider = _provider(fake_crud)
        row = _row(fake_crud)
        _gateway(provider, {
            ("POST", f"/v2/checkout/orders/{ORDER_ID}/capture"): _captured_order(row["id"], status="PENDING"),
        })
        await provider._dispatch_event(_event("PAYMENT.CAPTURE.DECLINED", _capture_resource(row["id"], status="DECLINED")))

        await provider._capture(ORDER_ID, row["id"])

        assert row["payment_status"] == "failed"

    async def test_a_capture_answered_declined_marks_the_row_failed(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud)
        _gateway(provider, {
            ("POST", f"/v2/checkout/orders/{ORDER_ID}/capture"): _captured_order(row["id"], status="DECLINED"),
        })

        await provider._dispatch_event(_event("CHECKOUT.ORDER.APPROVED", _approved_order(row["id"])))

        assert row["payment_status"] == "failed"

    async def test_an_unknown_capture_outcome_is_retried_by_the_webhook(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud)
        _gateway(provider, {
            ("POST", f"/v2/checkout/orders/{ORDER_ID}/capture"): GatewayUnavailable("PAYPAL", "timed out"),
        })

        result = await provider._dispatch_event(_event("CHECKOUT.ORDER.APPROVED", _approved_order(row["id"])))

        assert result["success"] is False
        assert row["payment_status"] == "pending"

    async def test_capture_never_downgrades_a_completed_row(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud, payment_status="completed", transaction_id=CAPTURE_ID)
        _gateway(provider, {
            ("POST", f"/v2/checkout/orders/{ORDER_ID}/capture"): _paypal_error(422, "ORDER_ALREADY_CAPTURED"),
            ("GET", f"/v2/checkout/orders/{ORDER_ID}"): _captured_order(row["id"]),
        })

        await provider._dispatch_event(_event("CHECKOUT.ORDER.APPROVED", _approved_order(row["id"])))

        assert row["payment_status"] == "completed"
        assert row["transaction_id"] == CAPTURE_ID


class TestVerifyPayment:
    async def test_an_approved_order_is_captured(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud)
        _gateway(provider, {
            ("GET", f"/v2/checkout/orders/{ORDER_ID}"): _approved_order(row["id"]),
            ("POST", f"/v2/checkout/orders/{ORDER_ID}/capture"): _captured_order(row["id"]),
        })

        result = await provider.verify_payment({"payment_id": ORDER_ID})

        assert result["data"] == {
            "transaction_id": row["id"], "order_id": ORDER_ID, "order_status": "COMPLETED",
            "capture_id": CAPTURE_ID, "status": "processing",
        }
        assert row["payment_status"] == "processing"

    async def test_an_unapproved_order_is_not_captured(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud)
        calls = _gateway(provider, {
            ("GET", f"/v2/checkout/orders/{ORDER_ID}"): {**_approved_order(row["id"]), "status": "PAYER_ACTION_REQUIRED"},
        })

        result = await provider.verify_payment({"payment_id": ORDER_ID})

        assert [c.method for c in calls] == ["GET"]
        assert result["data"]["status"] == "pending"
        assert result["data"]["order_status"] == "PAYER_ACTION_REQUIRED"

    async def test_verify_never_completes_the_row(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud)
        _gateway(provider, {("GET", f"/v2/checkout/orders/{ORDER_ID}"): _captured_order(row["id"])})

        result = await provider.verify_payment({"payment_id": ORDER_ID})

        assert row["payment_status"] == "pending"
        assert result["data"]["capture_id"] == CAPTURE_ID

    async def test_an_unknown_capture_outcome_is_processing(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud)
        _gateway(provider, {
            ("GET", f"/v2/checkout/orders/{ORDER_ID}"): _approved_order(row["id"]),
            ("POST", f"/v2/checkout/orders/{ORDER_ID}/capture"): GatewayUnavailable("PAYPAL", "timed out"),
        })

        result = await provider.verify_payment({"payment_id": ORDER_ID})

        assert result["data"]["status"] == "processing"
        assert result["data"]["outcome"] == "unknown"
        assert row["payment_status"] == "processing"

    async def test_a_refused_capture_reports_the_rows_real_status(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud)
        _gateway(provider, {
            ("GET", f"/v2/checkout/orders/{ORDER_ID}"): _approved_order(row["id"]),
            ("POST", f"/v2/checkout/orders/{ORDER_ID}/capture"): _paypal_error(422, "INSTRUMENT_DECLINED"),
        })

        result = await provider.verify_payment({"payment_id": ORDER_ID})

        assert result["data"]["status"] == "failed"
        assert result["data"]["order_status"] == "APPROVED"
        assert result["data"]["capture_id"] is None

    async def test_an_order_of_another_instance_is_not_found_and_not_captured(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud, payment_service="other")
        calls = _gateway(provider, {("GET", f"/v2/checkout/orders/{ORDER_ID}"): _approved_order(row["id"])})

        with pytest.raises(KirakException) as ei:
            await provider.verify_payment({"payment_id": ORDER_ID})

        assert ei.value.code == "TRANSACTION_NOT_FOUND"
        assert [c.method for c in calls] == ["GET"]


class TestCompletion:
    async def test_capture_completed_claims_the_row_once(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud, payment_status="processing")

        result = await provider._dispatch_event(_event("PAYMENT.CAPTURE.COMPLETED", _capture_resource(row["id"])))

        assert result == {
            "success": True, "message": "Payment completed", "transaction_id": row["id"],
            "payment_status": "completed", "user_id": "42", "amount": 1050, "currency": "USD",
        }
        assert row["payment_status"] == "completed"
        assert row["transaction_id"] == CAPTURE_ID
        assert row["currency"] == "USD"

    async def test_completion_is_reported_once_on_redelivery(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud)

        await provider._dispatch_event(_event("PAYMENT.CAPTURE.COMPLETED", _capture_resource(row["id"])))
        again = await provider._dispatch_event(_event("PAYMENT.CAPTURE.COMPLETED", _capture_resource(row["id"]), "WH-2"))

        assert again["already_processed"] is True

    async def test_jpy_amount_converts_back_to_minor_units(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud, amount=1000, currency="JPY")

        result = await provider._dispatch_event(
            _event("PAYMENT.CAPTURE.COMPLETED", _capture_resource(row["id"], value="1000", currency="JPY"))
        )

        assert (result["amount"], result["currency"]) == (1000, "JPY")

    async def test_an_unknown_currency_keeps_the_gateway_amount(self, fake_crud):
        """A currency no longer in ISO 4217 must not fail the webhook."""
        provider = _provider(fake_crud)
        row = _row(fake_crud, currency="BGN")

        result = await provider._dispatch_event(
            _event("PAYMENT.CAPTURE.COMPLETED", _capture_resource(row["id"], currency="BGN"))
        )

        assert (result["amount"], result["currency"]) == (1050, "BGN")
        assert row["payment_status"] == "completed"

    async def test_an_unknown_currency_refund_is_recorded(self, fake_crud):
        """Best-effort 2-decimal amounts keep the refund arithmetic working."""
        provider = _provider(fake_crud)
        row = _row(fake_crud, payment_status="completed", transaction_id=CAPTURE_ID, currency="BGN")

        partial = await provider._dispatch_event(_event(
            "PAYMENT.CAPTURE.REFUNDED", _refund_resource(value="4.00", total="4.00", currency="BGN", refund_id="R-1"),
        ))
        assert partial["success"] is True
        assert row["payment_status"] == "partially_refunded"
        await provider._dispatch_event(_event(
            "PAYMENT.CAPTURE.REFUNDED", _refund_resource(value="6.50", total="10.50", currency="BGN", refund_id="R-2"),
            "WH-2",
        ))

        assert row["payment_status"] == "refunded"
        assert [r["amount"] for r in row["refunded_meta"]["refunds"]] == [400, 650]

    async def test_the_documented_webhook_completes_end_to_end(self, fake_crud, payment_fixture):
        """PayPal's documented PAYMENT.CAPTURE.COMPLETED body, with a Kirak custom_id added."""
        from kirak.payments.operations.webhook import neutral_event

        provider = _provider(fake_crud)
        row = _row(fake_crud, amount=50000, transaction_id="9P99943869582473S")
        fixture = payment_fixture("paypal", "payment_capture_completed")
        event = json.loads(fixture["body"])
        event["resource"]["custom_id"] = str(row["id"])
        body = json.dumps(event).encode("utf-8")
        provider._paypal_http = AsyncMock(return_value={"verification_status": "SUCCESS"})

        result = await provider.handle_webhook({"service": "main", "payload": body, "headers": fixture["headers"]})

        assert result["data"]["transaction_id"] == row["id"]
        assert result["data"]["amount"] == 50000
        assert neutral_event(provider.EVENT_MAP[result["data"]["event_type"]]) == "payment_completed"
        assert row["transaction_id"] == "3Y662965014333303"

    @pytest.mark.parametrize("event_type", ["PAYMENT.CAPTURE.DECLINED", "PAYMENT.CAPTURE.DENIED"])
    async def test_a_declined_capture_is_failed(self, fake_crud, event_type):
        from kirak.payments.operations.webhook import neutral_event

        provider = _provider(fake_crud)
        row = _row(fake_crud, payment_status="processing")

        result = await provider._dispatch_event(_event(event_type, _capture_resource(row["id"], status="DECLINED")))

        assert result["success"] is True
        assert result["payment_status"] == "failed"
        assert row["payment_status"] == "failed"
        assert neutral_event(provider.EVENT_MAP[event_type]) == "payment_failed"

    async def test_a_decline_never_overwrites_a_completed_row(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud, payment_status="completed")

        result = await provider._dispatch_event(
            _event("PAYMENT.CAPTURE.DECLINED", _capture_resource(row["id"], status="DECLINED"))
        )

        assert row["payment_status"] == "completed"
        assert result["success"] is True
        assert result["already_processed"] is True

    async def test_a_pending_capture_stays_processing_with_no_event(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud)

        await provider._dispatch_event(_event("PAYMENT.CAPTURE.PENDING", _capture_resource(row["id"], status="PENDING")))

        assert row["payment_status"] == "processing"
        assert "PAYMENT.CAPTURE.PENDING" not in provider.EVENT_MAP


class TestForeignObjects:
    @pytest.mark.parametrize("event_type, resource", [
        ("CHECKOUT.ORDER.APPROVED", _approved_order(1)),
        ("PAYMENT.CAPTURE.COMPLETED", _capture_resource(1)),
        ("PAYMENT.CAPTURE.DECLINED", _capture_resource(1, status="DECLINED")),
        ("PAYMENT.CAPTURE.PENDING", _capture_resource(1, status="PENDING")),
        ("PAYMENT.CAPTURE.REFUNDED", _refund_resource(custom_id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001")),
        ("PAYMENT.REFUND.PENDING", _refund_resource(custom_id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", status="PENDING")),
    ])
    @pytest.mark.parametrize("service", [None, "other"])
    async def test_foreign_order_ignored(self, fake_crud, event_type, resource, service):
        """No row, or a row of another instance: success, nothing written, no event."""
        provider = _provider(fake_crud)
        if service:
            _row(fake_crud, payment_service=service, transaction_id=CAPTURE_ID)
        before = json.dumps(fake_crud.rows("transactions"), default=str)
        calls = _gateway(provider, {})

        result = await provider._dispatch_event(_event(event_type, resource))

        assert result["success"] is True
        assert result["already_processed"] is True
        assert calls == []
        assert json.dumps(fake_crud.rows("transactions"), default=str) == before

    async def test_a_non_numeric_custom_id_is_foreign(self, fake_crud):
        provider = _provider(fake_crud)
        _row(fake_crud, transaction_id=None)

        result = await provider._dispatch_event(
            _event("PAYMENT.CAPTURE.COMPLETED", {**_capture_resource(1), "custom_id": "order-77"})
        )

        assert result["already_processed"] is True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"


class TestRowLookup:
    async def test_the_order_id_wins_over_custom_id(self, fake_crud):
        """A capture event names both; the row holding the order id is the one completed."""
        provider = _provider(fake_crud)
        other = _row(fake_crud, transaction_id=None)
        row = _row(fake_crud)

        result = await provider._dispatch_event(_event("PAYMENT.CAPTURE.COMPLETED", _capture_resource(other["id"])))

        assert result["transaction_id"] == row["id"]
        assert row["payment_status"] == "completed"
        assert other["payment_status"] == "pending"

    async def test_custom_id_is_the_fallback_for_a_row_without_an_order_id(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud, transaction_id=None)

        result = await provider._dispatch_event(_event("PAYMENT.CAPTURE.COMPLETED", _capture_resource(row["id"])))

        assert result["transaction_id"] == row["id"]
        assert row["payment_status"] == "completed"

    async def test_the_fallback_needs_the_rows_own_reference(self, fake_crud):
        """Another Kirak database on the same PayPal account numbers its rows the same
        way; its custom_id carries its own reference."""
        provider = _provider(fake_crud)
        row = _row(fake_crud, transaction_id=None, payment_meta={"kirak_ref": "kirak-" + "a" * 32})
        other_db = {**_capture_resource(row["id"]), "custom_id": f"{row['id']}:kirak-{'b' * 32}"}
        old_style = {**_capture_resource(row["id"]), "custom_id": str(row["id"])}

        assert (await provider._dispatch_event(_event("PAYMENT.CAPTURE.COMPLETED", other_db)))["already_processed"] is True
        old = await provider._dispatch_event({**_event("PAYMENT.CAPTURE.COMPLETED", old_style), "id": "WH-old"})
        assert old["already_processed"] is True
        assert row["payment_status"] == "pending"
        own = {**_capture_resource(row["id"]), "custom_id": f"{row['id']}:kirak-{'a' * 32}"}
        await provider._dispatch_event({**_event("PAYMENT.CAPTURE.COMPLETED", own), "id": "WH-own"})
        assert row["payment_status"] == "completed"

    async def test_a_redelivered_capture_event_matches_by_capture_id(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud)
        event = _event("PAYMENT.CAPTURE.COMPLETED", _capture_resource(row["id"]))

        await provider._dispatch_event(event)
        again = await provider._dispatch_event({**event, "id": "WH-2"})

        assert row["transaction_id"] == CAPTURE_ID
        assert again["transaction_id"] == row["id"]
        assert again["already_processed"] is True

    async def test_retry_after_an_unknown_initiate_outcome_completes_the_retry_row(self, fake_crud):
        """First initiate times out (row A, no order id stored); the retry with the same key
        gets PayPal's original order X back and stores it on row B. The completion for X
        carries custom_id = A, yet completes B exactly once and leaves A alone."""
        provider = _provider(fake_crud)
        _gateway(provider, {("POST", "/v2/checkout/orders"): [
            GatewayUnavailable("PAYPAL", "timed out"), _created_order(),
        ]})

        with pytest.raises(GatewayUnavailable):
            await provider.initiate_payment(_params(idempotency_key="k-1"))
        retried = await provider.initiate_payment(_params(idempotency_key="k-1"))
        row_a, row_b = fake_crud.rows("transactions")
        event = _event("PAYMENT.CAPTURE.COMPLETED", _capture_resource(row_a["id"]))
        first = await provider._dispatch_event(event)
        again = await provider._dispatch_event({**event, "id": "WH-2"})

        assert retried["data"]["transaction_id"] == row_b["id"]
        assert first["transaction_id"] == row_b["id"]
        assert "already_processed" not in first
        assert again["already_processed"] is True
        assert row_b["payment_status"] == "completed"
        assert (row_a["payment_status"], row_a.get("transaction_id")) == ("failed", None)

    async def test_a_matching_custom_id_on_another_order_is_foreign(self, fake_crud):
        """Other software on the same PayPal account can reuse a numeric custom_id."""
        provider = _provider(fake_crud)
        row = _row(fake_crud)
        resource = _capture_resource(row["id"])
        resource["supplementary_data"]["related_ids"]["order_id"] = "8XX00000000000000"
        resource["id"] = "9YY00000000000000"

        result = await provider._dispatch_event(_event("PAYMENT.CAPTURE.COMPLETED", resource))

        assert result["already_processed"] is True
        assert row["payment_status"] == "pending"


class TestRefund:
    async def test_full_refund_sends_no_amount(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud, payment_status="completed", transaction_id=CAPTURE_ID)
        calls = _gateway(provider, {
            ("POST", f"/v2/payments/captures/{CAPTURE_ID}/refund"): {"id": REFUND_ID, "status": "completed"},
        })

        result = await provider.refund_payment({"payment_id": CAPTURE_ID})

        assert result["data"] == {"refund_id": REFUND_ID, "status": "completed", "capture_id": CAPTURE_ID}
        assert calls[0].json == {"custom_id": str(row["id"])}
        assert not calls[0].headers

    async def test_partial_refund_sends_major_units_and_the_request_id(self, fake_crud):
        provider = _provider(fake_crud)
        _row(fake_crud, payment_status="completed", transaction_id=CAPTURE_ID)
        calls = _gateway(provider, {
            ("POST", f"/v2/payments/captures/{CAPTURE_ID}/refund"): {"id": REFUND_ID, "status": "pending"},
        })

        result = await provider.refund_payment({
            "payment_id": CAPTURE_ID, "amount": 250, "currency": "USD", "idempotency_key": "refund-1",
        })

        assert result["data"]["status"] == "pending"
        assert calls[0].json["amount"] == {"currency_code": "USD", "value": "2.50"}
        assert calls[0].headers == {"PayPal-Request-Id": _scoped_request_id("refund", "42", "refund-1")}

    async def test_refund_request_id_always_uses_the_rows_user_id(self, fake_crud):
        """Stable per transaction: an admin passing another user_id must not change it."""
        provider = _provider(fake_crud)
        _row(fake_crud, payment_status="completed", transaction_id=CAPTURE_ID)
        calls = _gateway(provider, {
            ("POST", f"/v2/payments/captures/{CAPTURE_ID}/refund"): {"id": REFUND_ID, "status": "completed"},
        })

        await provider.refund_payment({"payment_id": CAPTURE_ID, "user_id": "7", "idempotency_key": "refund-1"})

        assert calls[0].headers == {"PayPal-Request-Id": _scoped_request_id("refund", "42", "refund-1")}

    async def test_partial_refund_uses_the_row_currency_when_none_is_given(self, fake_crud):
        provider = _provider(fake_crud)
        _row(fake_crud, payment_status="completed", transaction_id=CAPTURE_ID, amount=5000, currency="JPY")
        calls = _gateway(provider, {
            ("POST", f"/v2/payments/captures/{CAPTURE_ID}/refund"): {"id": REFUND_ID, "status": "completed"},
        })

        await provider.refund_payment({"payment_id": CAPTURE_ID, "amount": 1000})

        assert calls[0].json["amount"] == {"currency_code": "JPY", "value": "1000"}

    async def test_a_capture_of_another_instance_is_not_refunded(self, fake_crud):
        provider = _provider(fake_crud)
        _row(fake_crud, payment_status="completed", transaction_id=CAPTURE_ID, payment_service="other")
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.refund_payment({"payment_id": CAPTURE_ID})

        assert ei.value.code == "TRANSACTION_NOT_FOUND"
        assert calls == []

    async def test_refund_webhook_records_a_full_refund(self, fake_crud):
        from kirak.payments.operations.webhook import neutral_event

        provider = _provider(fake_crud)
        row = _row(fake_crud, payment_status="completed", transaction_id=CAPTURE_ID)

        result = await provider._dispatch_event(_event("PAYMENT.CAPTURE.REFUNDED", _refund_resource(custom_id=str(row["id"]))))

        assert result["payment_status"] == "refunded"
        assert row["payment_status"] == "refunded"
        assert row["refunded_meta"]["refunds"][0]["id"] == REFUND_ID
        assert row["refunded_meta"]["refunds"][0]["amount"] == 1050
        assert neutral_event(provider.EVENT_MAP["PAYMENT.CAPTURE.REFUNDED"]) == "refund_completed"

    async def test_refund_webhook_records_a_partial_refund(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud, payment_status="completed", transaction_id=CAPTURE_ID)

        await provider._dispatch_event(_event("PAYMENT.CAPTURE.REFUNDED", _refund_resource(value="2.50", total="2.50")))

        assert row["payment_status"] == "partially_refunded"
        assert row["refunded_meta"]["refunds"][0]["amount"] == 250

    async def test_two_partial_refunds_adding_up_end_refunded(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud, payment_status="completed", transaction_id=CAPTURE_ID)

        await provider._dispatch_event(_event(
            "PAYMENT.CAPTURE.REFUNDED", _refund_resource(value="4.00", total="4.00", refund_id="R-1"),
        ))
        assert row["payment_status"] == "partially_refunded"
        await provider._dispatch_event(_event(
            "PAYMENT.CAPTURE.REFUNDED", _refund_resource(value="6.50", total="10.50", refund_id="R-2"), "WH-2",
        ))

        assert row["payment_status"] == "refunded"

    @pytest.mark.parametrize("total", ["10.50", None])
    async def test_refunds_compare_to_amount_times_quantity(self, fake_crud, total):
        """A row of 3 x 10.50: refunding 10.50 is partial; the rest makes it REFUNDED."""
        provider = _provider(fake_crud)
        row = _row(fake_crud, payment_status="completed", transaction_id=CAPTURE_ID, quantity=3)

        await provider._dispatch_event(_event(
            "PAYMENT.CAPTURE.REFUNDED", _refund_resource(value="10.50", total=total, refund_id="R-1"),
        ))
        assert row["payment_status"] == "partially_refunded"
        await provider._dispatch_event(_event(
            "PAYMENT.CAPTURE.REFUNDED",
            _refund_resource(value="21.00", total="31.50" if total else None, refund_id="R-2"), "WH-2",
        ))

        assert row["payment_status"] == "refunded"

    async def test_without_a_total_the_recorded_refunds_are_summed(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud, payment_status="completed", transaction_id=CAPTURE_ID)

        await provider._dispatch_event(_event(
            "PAYMENT.CAPTURE.REFUNDED", _refund_resource(value="4.00", total=None, refund_id="R-1"),
        ))
        assert row["payment_status"] == "partially_refunded"
        await provider._dispatch_event(_event(
            "PAYMENT.CAPTURE.REFUNDED", _refund_resource(value="6.50", total=None, refund_id="R-2"), "WH-2",
        ))

        assert row["payment_status"] == "refunded"

    async def test_an_out_of_order_refund_never_downgrades_refunded(self, fake_crud):
        """The second refund (total = full) arrives first; the first (total = partial) later."""
        provider = _provider(fake_crud)
        row = _row(fake_crud, payment_status="completed", transaction_id=CAPTURE_ID)

        await provider._dispatch_event(_event(
            "PAYMENT.CAPTURE.REFUNDED", _refund_resource(value="6.50", total="10.50", refund_id="R-2"),
        ))
        await provider._dispatch_event(_event(
            "PAYMENT.CAPTURE.REFUNDED", _refund_resource(value="4.00", total="4.00", refund_id="R-1"), "WH-2",
        ))

        assert row["payment_status"] == "refunded"
        assert [r["id"] for r in row["refunded_meta"]["refunds"]] == ["R-2", "R-1"]

    @pytest.mark.parametrize("event_type, status", [
        ("PAYMENT.CAPTURE.REFUNDED", "COMPLETED"), ("PAYMENT.REFUND.PENDING", "PENDING"),
    ])
    async def test_a_foreign_custom_id_on_another_capture_is_ignored(self, fake_crud, event_type, status):
        """custom_id names a COMPLETED row of this instance that holds a different capture:
        another app on the account reused the number. No write, no event."""
        provider = _provider(fake_crud)
        row = _row(fake_crud, payment_status="completed", transaction_id="9ZZ00000000000000")
        before = json.dumps(row, default=str)

        result = await provider._dispatch_event(
            _event(event_type, _refund_resource(custom_id=str(row["id"]), status=status))
        )

        assert result["success"] is True
        assert result["already_processed"] is True
        assert json.dumps(row, default=str) == before

    async def test_a_refund_before_completion_is_not_recorded(self, fake_crud):
        """Refunds match by capture id only; before completion the row still holds the
        order id, so even a custom_id naming it (and its captured id) is not used."""
        provider = _provider(fake_crud)
        row = _row(fake_crud, payment_status="processing", ipn_dump={"capture_id": CAPTURE_ID})

        result = await provider._dispatch_event(
            _event("PAYMENT.CAPTURE.REFUNDED", _refund_resource(custom_id=str(row["id"])))
        )

        assert result["already_processed"] is True
        assert row["payment_status"] == "processing"

    async def test_a_dashboard_refund_is_found_by_its_capture(self, fake_crud):
        """No custom_id (refund made in PayPal's dashboard): the rel=up link names the capture."""
        provider = _provider(fake_crud)
        row = _row(fake_crud, payment_status="completed", transaction_id=CAPTURE_ID)

        result = await provider._dispatch_event(_event("PAYMENT.CAPTURE.REFUNDED", _refund_resource()))

        assert result["transaction_id"] == row["id"]
        assert row["payment_status"] == "refunded"

    async def test_a_repeated_refund_is_already_processed(self, fake_crud):
        provider = _provider(fake_crud)
        _row(fake_crud, payment_status="completed", transaction_id=CAPTURE_ID)
        event = _event("PAYMENT.CAPTURE.REFUNDED", _refund_resource())

        await provider._dispatch_event(event)
        again = await provider._dispatch_event({**event, "id": "WH-2"})

        assert again["already_processed"] is True

    async def test_a_pending_refund_is_reported_without_settling(self, fake_crud):
        from kirak.payments.operations.webhook import neutral_event

        provider = _provider(fake_crud)
        row = _row(fake_crud, payment_status="completed", transaction_id=CAPTURE_ID)

        result = await provider._dispatch_event(
            _event("PAYMENT.REFUND.PENDING", _refund_resource(custom_id=str(row["id"]), status="PENDING"))
        )

        assert result["success"] is True
        assert result["refund_id"] == REFUND_ID
        assert result["transaction_id"] == row["id"]
        assert "already_processed" not in result
        assert row["payment_status"] == "completed"
        assert "refunded_meta" not in row
        assert neutral_event(provider.EVENT_MAP["PAYMENT.REFUND.PENDING"]) == "refund_pending"

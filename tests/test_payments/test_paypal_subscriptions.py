# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""PayPal subscriptions, lifecycle, pause and disputes. Only the _paypal_http seam is
mocked.

Gateway responses and webhook resources follow the field paths of PayPal's
docs: subscription
resources carry id, plan_id, custom_id and status; PAYMENT.SALE.COMPLETED carries the
subscription id in billing_agreement_id and a v1 sale amount {total, currency}; a
dispute carries dispute_id, status and disputed_transactions[].seller_transaction_id.
"""
import hashlib
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kirak.core.exceptions import KirakException
from kirak.payments.services.paypal import PayPalProvider
from kirak.core.http import GatewayUnavailable
from tests.test_payments.conftest import fake_http, fake_id

SUB_ID = "I-BW452GLLEP1G"
PLAN_ID = "P-5ML4271244454362WXNWU5NQ"
NEW_PLAN_ID = "P-N12345678901234567890123"
SALE_ID = "80021663DE681814L"
SALE_ID_2 = "9T831932N1143334B"
CAPTURE_ID = "3C679366HH908993F"
DISPUTE_ID = "PP-D-27803"
APPROVE_URL = f"https://www.sandbox.paypal.com/webapps/billing/subscriptions?ba_token=BA-{SUB_ID}"


def _provider(fake_crud, **overrides):
    config = {
        "name": "main", "client_id": "cid", "client_secret": "csecret", "webhook_id": "WH",
        "success_url": "https://shop.example/ok", "cancel_url": "https://shop.example/cancel", **overrides,
    }
    payments = SimpleNamespace(_kirak=fake_crud, logger=MagicMock())
    return PayPalProvider(config=config, payments=payments)


PLAN = {"id": PLAN_ID, "billing_cycles": [
    {"tenure_type": "TRIAL", "pricing_scheme": {"fixed_price": {"value": "1.00", "currency_code": "USD"}}},
    {"tenure_type": "REGULAR", "pricing_scheme": {"fixed_price": {"value": "15.00", "currency_code": "USD"}}},
]}
PLAN_PATH = f"/v1/billing/plans/{PLAN_ID}"


def _gateway(provider, routes):
    """The plan read initiate_payment makes is answered with PLAN unless routes say otherwise,
    and not recorded."""
    routes = {("GET", PLAN_PATH): PLAN, **routes}

    def plan(method, path):
        return routes[(method, path)] if (method, path) == ("GET", PLAN_PATH) else None

    return fake_http(provider, "_paypal_http", routes, unrecorded=plan)


def _paypal_error(status, issue="INVALID_REQUEST"):
    return KirakException(
        f"PAYPAL gateway returned {status}", code="PAYPAL_ERROR", status_code=400,
        details={"status": status, "body": {"name": "UNPROCESSABLE_ENTITY", "details": [{"issue": issue}]}},
    )


def _rate_limited():
    """What http.request_json raises for a 429: the call was not processed, outcome unknown."""
    return GatewayUnavailable(
        "PAYPAL", "PAYPAL gateway returned 429", details={"status": 429, "body": {"name": "RATE_LIMIT_REACHED"}},
    )


def _created_subscription():
    return {
        "id": SUB_ID, "status": "APPROVAL_PENDING",
        "links": [
            {"href": APPROVE_URL, "rel": "approve", "method": "GET"},
            {"href": f"https://api-m.sandbox.paypal.com/v1/billing/subscriptions/{SUB_ID}", "rel": "self", "method": "GET"},
        ],
    }


def _params(**overrides):
    return {
        "user_id": "42", "amount": 1500, "currency": "USD", "name": "Pro Monthly", "type": "subscription",
        "subscription_plan_id": PLAN_ID, **overrides,
    }


def _initial_row(fake_crud, **fields):
    """The initial subscription transaction as initiate_payment leaves it."""
    data = {
        "user_id": "42", "payment_email": "buyer@example.com", "payment_status": "pending",
        "transaction_type": "subscription", "transaction_id": SUB_ID, "subscription_id": SUB_ID,
        "amount": 1500, "net_amount": 1500, "currency": "USD", "payment_service": "main", "ipn_dump": {}, **fields,
    }
    fake_crud._ids["transactions"] = fake_crud._ids.get("transactions", 0) + 1
    data["id"] = fake_id(fake_crud._ids["transactions"])
    fake_crud.rows("transactions").append(data)
    return data


def _payment_row(fake_crud, **fields):
    """A completed one-time payment (transaction_id = the capture id)."""
    return _initial_row(
        fake_crud, transaction_type="one_time", transaction_id=CAPTURE_ID, subscription_id=None,
        payment_status="completed", **fields,
    )


def _subscription_resource(status="active", custom_id=None, plan_id=PLAN_ID, sub_id=SUB_ID):
    resource = {"id": sub_id, "plan_id": plan_id, "status": status}
    if custom_id is not None:
        resource["custom_id"] = custom_id
    return resource


def _sale_resource(sale_id=SALE_ID, total="15.00", currency="USD", sub_id=SUB_ID):
    resource = {"id": sale_id, "state": "completed", "amount": {"total": total, "currency": currency}}
    if sub_id is not None:
        resource["billing_agreement_id"] = sub_id
    return resource


def _dispute_resource(seller_transaction_id=CAPTURE_ID, status="OPEN", value="15.00", currency="USD"):
    return {
        "dispute_id": DISPUTE_ID, "status": status, "reason": "MERCHANDISE_OR_SERVICE_NOT_RECEIVED",
        "dispute_amount": {"currency_code": currency, "value": value},
        "disputed_transactions": [{"seller_transaction_id": seller_transaction_id, "custom": "1"}],
    }


def _event(event_type, resource, event_id="WH-1"):
    return {"id": event_id, "event_type": event_type, "resource": resource}


def _neutral(provider, result, event_type):
    """The event after_webhook would see for a handler result of event_type."""
    from kirak.payments.operations.webhook import neutral_event

    if result.get("already_processed"):
        return None
    return neutral_event(provider.EVENT_MAP.get(result.get("event_type", event_type)))


async def _dispatch(provider, event_type, resource, event_id="WH-1"):
    result = await provider._dispatch_event(_event(event_type, resource, event_id))
    return result, _neutral(provider, result, event_type)


NEXT_BILLING = "2026-10-24T10:00:00Z"
NEXT_BILLING_AT = datetime(2026, 10, 24, 10, 0, tzinfo=timezone.utc)


def _sale_gateway(provider, next_billing_time=NEXT_BILLING, sub_id=SUB_ID):
    """A sale reads the subscription for its next billing time."""
    subscription = {"id": sub_id, "status": "active", "billing_info": {"next_billing_time": next_billing_time}}
    return _gateway(provider, {("GET", f"/v1/billing/subscriptions/{sub_id}"): subscription})


def _subscription(fake_crud):
    rows = fake_crud.rows("subscriptions")
    assert len(rows) <= 1
    return rows[0] if rows else None


class TestInitiateSubscription:
    async def test_creates_the_subscription_and_returns_the_approve_link(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/v1/billing/subscriptions"): _created_subscription()})

        result = await provider.initiate_payment(_params())

        [row] = fake_crud.rows("transactions")
        assert result["data"] == {
            "url": APPROVE_URL, "subscription_id": SUB_ID, "transaction_id": row["id"],
            "reference": row["payment_meta"]["kirak_ref"],
        }
        [call] = calls
        assert call.json == {
            "plan_id": PLAN_ID,
            "custom_id": f"{row['id']}:{row['payment_meta']['kirak_ref']}",
            "application_context": {
                "return_url": "https://shop.example/ok", "cancel_url": "https://shop.example/cancel",
            },
        }
        assert call.headers is None
        assert row["transaction_type"] == "subscription"
        assert row["transaction_id"] == SUB_ID
        assert row["subscription_id"] == SUB_ID
        assert (row["payment_status"], row["currency"], row["payment_service"]) == ("pending", "USD", "main")

    async def test_quantity_is_sent_when_given(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/v1/billing/subscriptions"): _created_subscription()})

        await provider.initiate_payment(_params(quantity=3))

        assert calls[0].json["quantity"] == "3"

    async def test_idempotency_key_is_sent_hashed_with_the_user(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/v1/billing/subscriptions"): _created_subscription()})

        await provider.initiate_payment(_params(idempotency_key="sub-1"))

        digest = hashlib.sha256(b"initiate:42:sub-1").hexdigest()
        assert calls[0].headers == {"PayPal-Request-Id": f"kirak-{digest}"}

    async def test_plan_id_is_required_and_nothing_is_saved(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.initiate_payment(_params(subscription_plan_id=None))

        assert ei.value.code == "MISSING_SUBSCRIPTION_PLAN_ID"
        assert ei.value.status_code == 400
        assert calls == []
        assert fake_crud.rows("transactions") == []

    async def test_a_4xx_marks_the_row_failed(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {("POST", "/v1/billing/subscriptions"): _paypal_error(422, "INVALID_PLAN")})

        with pytest.raises(KirakException):
            await provider.initiate_payment(_params())

        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "failed"

    @pytest.mark.parametrize("error", [
        GatewayUnavailable("PAYPAL", "PAYPAL request timed out"),
        _rate_limited(),
    ])
    async def test_an_unknown_outcome_marks_the_row_failed(self, fake_crud, error):
        """The buyer never got the approval link, so nothing can be paid on this row."""
        provider = _provider(fake_crud)
        _gateway(provider, {("POST", "/v1/billing/subscriptions"): error})

        with pytest.raises(GatewayUnavailable):
            await provider.initiate_payment(_params())

        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "failed"

    async def test_the_row_records_the_plans_regular_price(self, fake_crud):
        """PayPal charges the plan; the caller's amount / currency are not trusted."""
        provider = _provider(fake_crud)
        _gateway(provider, {("POST", "/v1/billing/subscriptions"): _created_subscription()})

        await provider.initiate_payment(_params(amount=1, currency="EUR"))

        [row] = fake_crud.rows("transactions")
        assert (row["amount"], row["currency"]) == (1500, "USD")


class TestLifecycle:
    async def test_cancel_posts_the_reason(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", f"/v1/billing/subscriptions/{SUB_ID}/cancel"): None})

        result = await provider.cancel_subscription({"subscription_id": SUB_ID, "reason": "Too expensive"})

        assert calls[0].json == {"reason": "Too expensive"}
        assert result["data"] == {"subscription_id": SUB_ID, "status": "canceled"}
        assert fake_crud.rows("subscriptions") == []

    async def test_cancel_has_a_default_reason(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", f"/v1/billing/subscriptions/{SUB_ID}/cancel"): None})

        await provider.cancel_subscription({"subscription_id": SUB_ID})

        assert calls[0].json == {"reason": "Requested by merchant"}

    async def test_cancel_at_period_end_is_not_supported(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.cancel_subscription({"subscription_id": SUB_ID, "at_period_end": True})

        assert (ei.value.code, ei.value.status_code) == ("NOT_SUPPORTED", 501)
        assert calls == []

    async def test_update_revises_the_plan_and_returns_the_approve_link(self, fake_crud):
        provider = _provider(fake_crud)
        revised = {"plan_id": NEW_PLAN_ID, "links": [{"href": APPROVE_URL, "rel": "approve", "method": "GET"}]}
        calls = _gateway(provider, {("POST", f"/v1/billing/subscriptions/{SUB_ID}/revise"): revised})

        result = await provider.update_subscription({"subscription_id": SUB_ID, "new_plan_id": NEW_PLAN_ID})

        assert calls[0].json == {"plan_id": NEW_PLAN_ID}
        assert result["data"] == {"subscription_id": SUB_ID, "plan_id": NEW_PLAN_ID, "url": APPROVE_URL}

    async def test_update_sends_quantity_when_given(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", f"/v1/billing/subscriptions/{SUB_ID}/revise"): {"links": []}})

        result = await provider.update_subscription({"subscription_id": SUB_ID, "new_plan_id": NEW_PLAN_ID, "quantity": 2})

        assert calls[0].json == {"plan_id": NEW_PLAN_ID, "quantity": "2"}
        assert result["data"]["url"] is None

    async def test_update_does_not_change_the_local_plan(self, fake_crud):
        provider = _provider(fake_crud)
        fake_crud.rows("subscriptions").append({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "subscription_id": SUB_ID, "plan_id": PLAN_ID, "status": "active"})
        _gateway(provider, {("POST", f"/v1/billing/subscriptions/{SUB_ID}/revise"): {"links": []}})

        await provider.update_subscription({"subscription_id": SUB_ID, "new_plan_id": NEW_PLAN_ID})

        assert _subscription(fake_crud)["plan_id"] == PLAN_ID

    async def test_update_needs_a_new_plan(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.update_subscription({"subscription_id": SUB_ID})

        assert ei.value.code == "MISSING_NEW_PLAN_ID"

    @pytest.mark.parametrize("operation", ["cancel_subscription", "update_subscription", "pause_subscription", "resume_subscription"])
    async def test_subscription_id_is_required(self, fake_crud, operation):
        provider = _provider(fake_crud)
        _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await getattr(provider, operation)({"new_plan_id": NEW_PLAN_ID})

        assert ei.value.code == "MISSING_SUBSCRIPTION_ID"

    async def test_a_gateway_error_propagates(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {("POST", f"/v1/billing/subscriptions/{SUB_ID}/cancel"): _paypal_error(422, "SUBSCRIPTION_STATUS_INVALID")})

        with pytest.raises(KirakException) as ei:
            await provider.cancel_subscription({"subscription_id": SUB_ID})

        assert ei.value.code == "PAYPAL_ERROR"


class TestPause:
    async def test_pause_suspends_with_a_reason(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", f"/v1/billing/subscriptions/{SUB_ID}/suspend"): None})

        result = await provider.pause_subscription({"subscription_id": SUB_ID})

        assert calls[0].json == {"reason": "Requested by merchant"}
        assert result["data"] == {"subscription_id": SUB_ID, "status": "paused"}

    async def test_resume_activates(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", f"/v1/billing/subscriptions/{SUB_ID}/activate"): None})

        result = await provider.resume_subscription({"subscription_id": SUB_ID, "reason": "Back again"})

        assert calls[0].json == {"reason": "Back again"}
        assert result["data"] == {"subscription_id": SUB_ID, "status": "active"}


class TestGetDispute:
    async def test_reads_the_dispute(self, fake_crud):
        provider = _provider(fake_crud)
        dispute = _dispute_resource(status="WAITING_FOR_SELLER_RESPONSE")
        calls = _gateway(provider, {("GET", f"/v1/customer/disputes/{DISPUTE_ID}"): dispute})

        result = await provider.get_dispute({"dispute_id": DISPUTE_ID})

        assert calls[0].method == "GET"
        assert result["data"] == {"dispute_id": DISPUTE_ID, "status": "WAITING_FOR_SELLER_RESPONSE", "dispute": dispute}

    async def test_dispute_id_is_required(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.get_dispute({})

        assert ei.value.code == "MISSING_DISPUTE_ID"


class TestCapabilities:
    def test_capabilities(self, fake_crud):
        assert sorted(_provider(fake_crud).capabilities) == [
            "dispute_evidence", "dispute_read", "disputes", "off_session", "pause", "payment_methods",
            "subscription_cancel", "subscription_lifecycle", "subscription_update", "subscriptions",
        ]


class TestDisputeEvidence:
    """PayPal takes evidence as multipart with only the "input" JSON part."""

    EVIDENCE = {"evidences": [{
        "evidence_type": "PROOF_OF_FULFILLMENT",
        "evidence_info": {"tracking_info": [{"carrier_name": "UPS", "tracking_number": "1Z999"}]},
        "notes": "Delivered on 2026-10-01",
    }]}

    async def test_evidence_without_files_is_sent_as_the_input_part(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {
            ("POST", f"/v1/customer/disputes/{DISPUTE_ID}/provide-evidence"): None,
            ("GET", f"/v1/customer/disputes/{DISPUTE_ID}"): {"dispute_id": DISPUTE_ID, "status": "UNDER_REVIEW"},
        })

        result = await provider.submit_dispute_evidence({"dispute_id": DISPUTE_ID, "evidence": self.EVIDENCE})

        [(name, (filename, content, content_type))] = calls[0].files
        assert (name, filename, content_type) == ("input", None, "application/json")
        assert json.loads(content) == self.EVIDENCE
        assert result["data"] == {"dispute_id": DISPUTE_ID, "status": "UNDER_REVIEW"}

    async def test_files_are_added_as_evidence_files(self, fake_crud):
        import base64

        provider = _provider(fake_crud)
        calls = _gateway(provider, {
            ("POST", f"/v1/customer/disputes/{DISPUTE_ID}/provide-evidence"): None,
            ("GET", f"/v1/customer/disputes/{DISPUTE_ID}"): {"status": "UNDER_REVIEW"},
        })
        document = {"filename": "receipt.pdf", "content": base64.b64encode(b"%PDF").decode(), "content_type": "application/pdf"}

        await provider.submit_dispute_evidence({"dispute_id": DISPUTE_ID, "evidence": self.EVIDENCE, "files": [document]})

        assert calls[0].files[1] == ("evidence_file", ("receipt.pdf", b"%PDF", "application/pdf"))

    async def test_evidence_is_required(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.submit_dispute_evidence({"dispute_id": DISPUTE_ID, "evidence": {}})

        assert (ei.value.code, ei.value.status_code) == ("MISSING_EVIDENCE", 400)


class TestSubscriptionEvents:
    async def test_activated_saves_the_subscription_with_currency(self, fake_crud):
        provider = _provider(fake_crud)
        row = _initial_row(fake_crud, currency="EUR")

        result, event = await _dispatch(provider, "BILLING.SUBSCRIPTION.ACTIVATED", _subscription_resource())

        assert event == "subscription_updated"
        sub = _subscription(fake_crud)
        assert sub["subscription_id"] == SUB_ID
        assert (sub["user_id"], sub["payment_service"], sub["plan_id"]) == ("42", "main", PLAN_ID)
        assert (sub["status"], sub["currency"], sub["payment_email"]) == ("active", "EUR", "buyer@example.com")
        assert result["transaction_id"] == row["id"]
        assert result["user_id"] == "42"
        assert result["subscription_id"] == SUB_ID
        # Activation is not a payment: the initial row waits for the first sale.
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_activated_redelivered_is_already_processed(self, fake_crud):
        provider = _provider(fake_crud)
        _initial_row(fake_crud)

        await _dispatch(provider, "BILLING.SUBSCRIPTION.ACTIVATED", _subscription_resource())
        again, event = await _dispatch(provider, "BILLING.SUBSCRIPTION.ACTIVATED", _subscription_resource(), "WH-2")

        assert again["already_processed"] is True
        assert event is None
        assert len(fake_crud.rows("subscriptions")) == 1

    @pytest.mark.parametrize("event_type, status, stored, neutral", [
        ("BILLING.SUBSCRIPTION.UPDATED", "active", "active", "subscription_updated"),
        ("BILLING.SUBSCRIPTION.SUSPENDED", "SUSPENDED", "paused", "subscription_updated"),
        ("BILLING.SUBSCRIPTION.CANCELLED", "CANCELLED", "canceled", "subscription_cancelled"),
        ("BILLING.SUBSCRIPTION.EXPIRED", "EXPIRED", "canceled", "subscription_cancelled"),
    ])
    async def test_status_events(self, fake_crud, event_type, status, stored, neutral):
        provider = _provider(fake_crud)
        _initial_row(fake_crud)
        await _dispatch(provider, "BILLING.SUBSCRIPTION.ACTIVATED", _subscription_resource(plan_id="P-OLD"), "WH-0")

        result, event = await _dispatch(provider, event_type, _subscription_resource(status))

        assert event == neutral
        assert (_subscription(fake_crud)["status"], _subscription(fake_crud)["plan_id"]) == (stored, PLAN_ID)
        again, repeat = await _dispatch(provider, event_type, _subscription_resource(status), "WH-2")
        assert again["already_processed"] is True
        assert repeat is None

    async def test_updated_records_a_revised_plan(self, fake_crud):
        provider = _provider(fake_crud)
        _initial_row(fake_crud)
        await _dispatch(provider, "BILLING.SUBSCRIPTION.ACTIVATED", _subscription_resource(), "WH-0")

        result, event = await _dispatch(provider, "BILLING.SUBSCRIPTION.UPDATED", _subscription_resource(plan_id=NEW_PLAN_ID))

        assert event == "subscription_updated"
        assert _subscription(fake_crud)["plan_id"] == NEW_PLAN_ID

    async def test_payment_failed_is_past_due(self, fake_crud):
        provider = _provider(fake_crud)
        _initial_row(fake_crud)
        await _dispatch(provider, "BILLING.SUBSCRIPTION.ACTIVATED", _subscription_resource(), "WH-0")

        result, event = await _dispatch(provider, "BILLING.SUBSCRIPTION.PAYMENT.FAILED", _subscription_resource())

        assert event == "subscription_past_due"
        assert _subscription(fake_crud)["status"] == "past_due"
        again, repeat = await _dispatch(provider, "BILLING.SUBSCRIPTION.PAYMENT.FAILED", _subscription_resource(), "WH-2")
        assert again["already_processed"] is True
        assert repeat is None

    @pytest.mark.parametrize("late", ["BILLING.SUBSCRIPTION.ACTIVATED", "BILLING.SUBSCRIPTION.UPDATED", "BILLING.SUBSCRIPTION.PAYMENT.FAILED"])
    async def test_a_cancelled_subscription_is_never_revived(self, fake_crud, late):
        provider = _provider(fake_crud)
        _initial_row(fake_crud)
        await _dispatch(provider, "BILLING.SUBSCRIPTION.CANCELLED", _subscription_resource("CANCELLED"), "WH-0")

        result, event = await _dispatch(provider, late, _subscription_resource("active"))

        assert result["already_processed"] is True
        assert event is None
        assert _subscription(fake_crud)["status"] == "canceled"

    async def test_custom_id_is_the_fallback_for_a_row_without_the_subscription_id(self, fake_crud):
        provider = _provider(fake_crud)
        row = _initial_row(fake_crud, transaction_id=None, subscription_id=None)

        result, event = await _dispatch(
            provider, "BILLING.SUBSCRIPTION.ACTIVATED", _subscription_resource(custom_id=str(row["id"])),
        )

        assert event == "subscription_updated"
        stored = fake_crud.rows("transactions")[0]
        assert (stored["transaction_id"], stored["subscription_id"]) == (SUB_ID, SUB_ID)
        assert _subscription(fake_crud)["subscription_id"] == SUB_ID

    async def test_the_subscription_id_wins_over_custom_id(self, fake_crud):
        provider = _provider(fake_crud)
        first = _initial_row(fake_crud, transaction_id=None, subscription_id=None)
        retry = _initial_row(fake_crud)

        result, _ = await _dispatch(
            provider, "BILLING.SUBSCRIPTION.ACTIVATED", _subscription_resource(custom_id=str(first["id"])),
        )

        assert result["transaction_id"] == retry["id"]
        assert fake_crud.rows("transactions")[0]["subscription_id"] is None

    @pytest.mark.parametrize("setup", ["no_row", "other_instance", "custom_id_row_holds_another_subscription"])
    async def test_foreign_subscriptions_are_ignored(self, fake_crud, setup):
        provider = _provider(fake_crud)
        custom_id = None
        if setup == "other_instance":
            _initial_row(fake_crud, payment_service="other")
        if setup == "custom_id_row_holds_another_subscription":
            row = _initial_row(fake_crud, transaction_id="I-OTHER", subscription_id="I-OTHER")
            custom_id = str(row["id"])

        result, event = await _dispatch(
            provider, "BILLING.SUBSCRIPTION.ACTIVATED", _subscription_resource(custom_id=custom_id),
        )

        assert result["success"] is True
        assert result["already_processed"] is True
        assert event is None
        assert fake_crud.rows("subscriptions") == []


class TestSaleEvents:
    async def test_the_first_sale_completes_the_initial_row(self, fake_crud):
        provider = _provider(fake_crud)
        _sale_gateway(provider)
        row = _initial_row(fake_crud)

        result, event = await _dispatch(provider, "PAYMENT.SALE.COMPLETED", _sale_resource())

        assert event == "payment_completed"
        [stored] = fake_crud.rows("transactions")
        assert (stored["payment_status"], stored["transaction_id"], stored["subscription_id"]) == ("completed", SALE_ID, SUB_ID)
        assert stored["ipn_dump"]["sale_id"] == SALE_ID
        assert result["transaction_id"] == row["id"]
        assert (result["amount"], result["currency"], result["user_id"]) == (1500, "USD", "42")

    async def test_later_sales_are_renewals(self, fake_crud):
        provider = _provider(fake_crud)
        _sale_gateway(provider)
        initial = _initial_row(fake_crud)
        await _dispatch(provider, "PAYMENT.SALE.COMPLETED", _sale_resource(), "WH-0")

        result, event = await _dispatch(provider, "PAYMENT.SALE.COMPLETED", _sale_resource(SALE_ID_2, total="15.00"))

        assert event == "subscription_renewed"
        first, renewal = fake_crud.rows("transactions")
        assert first["id"] == initial["id"]
        assert renewal["transaction_id"] == SALE_ID_2
        assert renewal["transaction_type"] == "subscription_renewal"
        assert (renewal["subscription_id"], renewal["payment_service"], renewal["user_id"]) == (SUB_ID, "main", "42")
        assert (renewal["payment_status"], renewal["amount"], renewal["net_amount"], renewal["currency"]) == (
            "completed", 1500, 1500, "USD",
        )
        assert result["transaction_id"] == renewal["id"]
        assert (result["amount"], result["currency"]) == (1500, "USD")

    @pytest.mark.parametrize("sale_id", [SALE_ID, SALE_ID_2])
    async def test_a_redelivered_sale_is_already_processed(self, fake_crud, sale_id):
        provider = _provider(fake_crud)
        _sale_gateway(provider)
        _initial_row(fake_crud)
        await _dispatch(provider, "PAYMENT.SALE.COMPLETED", _sale_resource(), "WH-0")
        await _dispatch(provider, "PAYMENT.SALE.COMPLETED", _sale_resource(SALE_ID_2), "WH-1")

        again, event = await _dispatch(provider, "PAYMENT.SALE.COMPLETED", _sale_resource(sale_id), "WH-2")

        assert again["already_processed"] is True
        assert event is None
        assert len(fake_crud.rows("transactions")) == 2

    async def test_a_renewal_after_a_settled_initial_row(self, fake_crud):
        provider = _provider(fake_crud)
        _sale_gateway(provider)
        _initial_row(fake_crud, payment_status="refunded", transaction_id="SALE-OLD")

        result, event = await _dispatch(provider, "PAYMENT.SALE.COMPLETED", _sale_resource())

        assert event == "subscription_renewed"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "refunded"
        assert fake_crud.rows("transactions")[1]["transaction_id"] == SALE_ID

    @pytest.mark.parametrize("total, currency, amount", [("15.00", "USD", 1500), ("1500", "JPY", 1500), ("150", "HUF", 15000)])
    async def test_the_sale_amount_uses_its_own_currency(self, fake_crud, total, currency, amount):
        provider = _provider(fake_crud)
        _sale_gateway(provider)
        _initial_row(fake_crud, currency=None)

        result, _ = await _dispatch(provider, "PAYMENT.SALE.COMPLETED", _sale_resource(total=total, currency=currency))

        assert (result["amount"], result["currency"]) == (amount, currency)
        assert fake_crud.rows("transactions")[0]["currency"] == currency

    async def test_a_sale_reactivates_a_past_due_subscription(self, fake_crud):
        provider = _provider(fake_crud)
        _sale_gateway(provider)
        _initial_row(fake_crud)
        await _dispatch(provider, "BILLING.SUBSCRIPTION.ACTIVATED", _subscription_resource(), "WH-0")
        await _dispatch(provider, "BILLING.SUBSCRIPTION.PAYMENT.FAILED", _subscription_resource(), "WH-1")

        await _dispatch(provider, "PAYMENT.SALE.COMPLETED", _sale_resource())

        assert _subscription(fake_crud)["status"] == "active"

    @pytest.mark.parametrize("setup", ["no_subscription_id", "unknown_subscription", "other_instance"])
    async def test_foreign_sales_are_ignored(self, fake_crud, setup):
        provider = _provider(fake_crud)
        _initial_row(fake_crud, payment_service="other" if setup == "other_instance" else "main")
        sub_id = {"no_subscription_id": None, "unknown_subscription": "I-UNKNOWN"}.get(setup, SUB_ID)

        result, event = await _dispatch(provider, "PAYMENT.SALE.COMPLETED", _sale_resource(sub_id=sub_id))

        assert result["success"] is True
        assert result["already_processed"] is True
        assert event is None
        assert len(fake_crud.rows("transactions")) == 1
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_a_lost_claim_for_the_same_sale_is_already_processed(self, fake_crud):
        """A concurrent delivery of the same sale won the claim between the dedup read and
        this delivery's claim: no renewal row, no event."""
        provider = _provider(fake_crud)
        _sale_gateway(provider)
        _initial_row(fake_crud)
        claim = provider.claim_completion

        async def lost(tid, data):
            assert await claim(tid, data)
            return False

        provider.claim_completion = lost

        result, event = await _dispatch(provider, "PAYMENT.SALE.COMPLETED", _sale_resource())

        assert result["already_processed"] is True
        assert event is None
        assert len(fake_crud.rows("transactions")) == 1

    async def test_a_claim_lost_to_another_sale_saves_a_renewal(self, fake_crud):
        provider = _provider(fake_crud)
        _sale_gateway(provider)
        _initial_row(fake_crud)
        claim = provider.claim_completion

        async def lost(tid, data):
            assert await claim(tid, {**data, "transaction_id": SALE_ID_2})
            return False

        provider.claim_completion = lost

        result, event = await _dispatch(provider, "PAYMENT.SALE.COMPLETED", _sale_resource())

        assert event == "subscription_renewed"
        assert [r["transaction_id"] for r in fake_crud.rows("transactions")] == [SALE_ID_2, SALE_ID]

    async def test_a_sale_before_activated_completes_the_initial_row(self, fake_crud):
        provider = _provider(fake_crud)
        _sale_gateway(provider)
        _initial_row(fake_crud)

        result, event = await _dispatch(provider, "PAYMENT.SALE.COMPLETED", _sale_resource(), "WH-0")
        activated, activated_event = await _dispatch(
            provider, "BILLING.SUBSCRIPTION.ACTIVATED",
            {**_subscription_resource(), "billing_info": {"next_billing_time": NEXT_BILLING}},
        )

        assert event == "payment_completed"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"
        assert activated_event == "subscription_updated"
        assert (_subscription(fake_crud)["status"], _subscription(fake_crud)["expires_on"]) == ("active", NEXT_BILLING_AT)

    async def test_a_sale_does_not_reactivate_a_suspended_subscription(self, fake_crud):
        provider = _provider(fake_crud)
        _sale_gateway(provider)
        _initial_row(fake_crud)
        await _dispatch(provider, "BILLING.SUBSCRIPTION.SUSPENDED", _subscription_resource("SUSPENDED"), "WH-0")

        await _dispatch(provider, "PAYMENT.SALE.COMPLETED", _sale_resource())

        assert _subscription(fake_crud)["status"] == "paused"

    async def test_a_sale_sets_expires_on_and_amount(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _sale_gateway(provider)
        _initial_row(fake_crud)
        await _dispatch(provider, "BILLING.SUBSCRIPTION.ACTIVATED", _subscription_resource(), "WH-0")

        await _dispatch(provider, "PAYMENT.SALE.COMPLETED", _sale_resource(total="15.00"))

        sub = _subscription(fake_crud)
        assert (sub["expires_on"], sub["amount"], sub["net_amount"]) == (NEXT_BILLING_AT, 1500, 1500)
        assert [(c.method, c.path) for c in calls] == [("GET", f"/v1/billing/subscriptions/{SUB_ID}")]

    async def test_a_refused_subscription_read_still_records_the_sale(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/v1/billing/subscriptions/{SUB_ID}"): _paypal_error(404, "RESOURCE_NOT_FOUND")})
        _initial_row(fake_crud)
        await _dispatch(provider, "BILLING.SUBSCRIPTION.ACTIVATED", _subscription_resource(), "WH-0")

        result, event = await _dispatch(provider, "PAYMENT.SALE.COMPLETED", _sale_resource())

        assert event == "payment_completed"
        assert _subscription(fake_crud).get("expires_on") is None
        assert _subscription(fake_crud)["amount"] == 1500

    @pytest.mark.parametrize("error", [
        GatewayUnavailable("PAYPAL", "timed out"),
        _rate_limited(),
    ])
    async def test_an_unknown_subscription_read_fails_before_any_write(self, fake_crud, error):
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/v1/billing/subscriptions/{SUB_ID}"): error})
        _initial_row(fake_crud)
        await _dispatch(provider, "BILLING.SUBSCRIPTION.ACTIVATED", _subscription_resource(), "WH-0")
        transactions = [dict(r) for r in fake_crud.rows("transactions")]
        subscriptions = [dict(r) for r in fake_crud.rows("subscriptions")]

        result = await provider._dispatch_event(_event("PAYMENT.SALE.COMPLETED", _sale_resource()))

        assert result["success"] is False
        assert fake_crud.rows("transactions") == transactions
        assert fake_crud.rows("subscriptions") == subscriptions


class TestSubscriptionTimes:
    async def test_activated_sets_expires_on_from_next_billing_time(self, fake_crud):
        provider = _provider(fake_crud)
        _initial_row(fake_crud)

        await _dispatch(
            provider, "BILLING.SUBSCRIPTION.ACTIVATED",
            {**_subscription_resource(), "billing_info": {"next_billing_time": NEXT_BILLING}},
        )

        sub = _subscription(fake_crud)
        assert sub["expires_on"] == NEXT_BILLING_AT
        # PayPal's plan price is not on the subscription: the initial transaction's is used.
        assert (sub["amount"], sub["net_amount"], sub["currency"]) == (1500, 1500, "USD")

    @pytest.mark.parametrize("value, expected", [
        ("2026-10-01T10:00:00Z", datetime(2026, 10, 1, 10, 0, tzinfo=timezone.utc)),
        ("not-a-time", None),
    ])
    async def test_next_billing_time_parsing(self, fake_crud, value, expected):
        provider = _provider(fake_crud)
        _initial_row(fake_crud)

        result, event = await _dispatch(
            provider, "BILLING.SUBSCRIPTION.ACTIVATED",
            {**_subscription_resource(), "billing_info": {"next_billing_time": value}},
        )

        assert event == "subscription_updated"
        assert _subscription(fake_crud)["expires_on"] == expected

    def test_z_suffix_parses_without_python_311(self, fake_crud, monkeypatch):
        """Before 3.11 fromisoformat rejects a trailing Z; simulate that parser."""
        import kirak.payments.services.paypal as paypal_module

        class StrictDatetime(datetime):
            @classmethod
            def fromisoformat(cls, value):
                if value.endswith("Z"):
                    raise ValueError("Invalid isoformat string")
                return datetime.fromisoformat(value)

        monkeypatch.setattr(paypal_module, "datetime", StrictDatetime)

        parsed = _provider(fake_crud)._next_billing_time({"billing_info": {"next_billing_time": "2026-10-01T10:00:00Z"}})

        assert parsed == datetime(2026, 10, 1, 10, 0, tzinfo=timezone.utc)

    async def test_a_new_billing_time_alone_is_written_but_reports_nothing(self, fake_crud):
        provider = _provider(fake_crud)
        _initial_row(fake_crud)
        await _dispatch(provider, "BILLING.SUBSCRIPTION.ACTIVATED", _subscription_resource(), "WH-0")

        result, event = await _dispatch(
            provider, "BILLING.SUBSCRIPTION.UPDATED",
            {**_subscription_resource(), "billing_info": {"next_billing_time": NEXT_BILLING}},
        )

        assert event is None
        assert _subscription(fake_crud)["expires_on"] == NEXT_BILLING_AT

    async def test_payment_failed_never_overwrites_suspended(self, fake_crud):
        provider = _provider(fake_crud)
        _initial_row(fake_crud)
        await _dispatch(provider, "BILLING.SUBSCRIPTION.SUSPENDED", _subscription_resource("SUSPENDED"), "WH-0")

        result, event = await _dispatch(provider, "BILLING.SUBSCRIPTION.PAYMENT.FAILED", _subscription_resource("SUSPENDED"))

        assert result["already_processed"] is True
        assert event is None
        assert _subscription(fake_crud)["status"] == "paused"


class TestDisputeEvents:
    @pytest.mark.parametrize("event_type, neutral", [
        ("CUSTOMER.DISPUTE.CREATED", "dispute_created"),
        ("CUSTOMER.DISPUTE.UPDATED", "dispute_updated"),
        ("CUSTOMER.DISPUTE.RESOLVED", "dispute_updated"),
    ])
    async def test_dispute_events_are_reported_without_a_row_write(self, fake_crud, event_type, neutral):
        provider = _provider(fake_crud)
        row = _payment_row(fake_crud)
        before = dict(row)

        result, event = await _dispatch(provider, event_type, _dispute_resource())

        assert event == neutral
        assert result["dispute_id"] == DISPUTE_ID
        assert result["dispute_status"] == "OPEN"
        assert (result["transaction_id"], result["user_id"]) == (row["id"], "42")
        assert (result["amount"], result["currency"]) == (1500, "USD")
        assert fake_crud.rows("transactions")[0] == before

    async def test_a_dispute_on_a_subscription_sale_is_matched(self, fake_crud):
        provider = _provider(fake_crud)
        row = _initial_row(fake_crud, transaction_id=SALE_ID, payment_status="completed")

        result, event = await _dispatch(provider, "CUSTOMER.DISPUTE.CREATED", _dispute_resource(seller_transaction_id=SALE_ID))

        assert event == "dispute_created"
        assert result["transaction_id"] == row["id"]

    async def test_dispute_amount_uses_its_own_currency(self, fake_crud):
        provider = _provider(fake_crud)
        _payment_row(fake_crud)

        result, _ = await _dispatch(provider, "CUSTOMER.DISPUTE.CREATED", _dispute_resource(value="100", currency="HUF"))

        assert (result["amount"], result["currency"]) == (10000, "HUF")

    @pytest.mark.parametrize("setup", ["unknown_transaction", "other_instance"])
    async def test_foreign_disputes_are_ignored(self, fake_crud, setup):
        provider = _provider(fake_crud)
        _payment_row(fake_crud, payment_service="other" if setup == "other_instance" else "main")
        seller_id = "UNKNOWN" if setup == "unknown_transaction" else CAPTURE_ID

        result, event = await _dispatch(provider, "CUSTOMER.DISPUTE.CREATED", _dispute_resource(seller_transaction_id=seller_id))

        assert result["success"] is True
        assert result["already_processed"] is True
        assert event is None


class TestRedeliveryThroughTheWebhook:
    @pytest.mark.parametrize("event_type, resource", [
        ("BILLING.SUBSCRIPTION.ACTIVATED", _subscription_resource()),
        ("BILLING.SUBSCRIPTION.CANCELLED", _subscription_resource("CANCELLED")),
        ("BILLING.SUBSCRIPTION.PAYMENT.FAILED", _subscription_resource()),
        ("PAYMENT.SALE.COMPLETED", _sale_resource()),
        ("CUSTOMER.DISPUTE.CREATED", _dispute_resource(seller_transaction_id=SUB_ID)),
    ])
    async def test_same_event_id_is_already_processed(self, fake_crud, event_type, resource):
        provider = _provider(fake_crud)
        _initial_row(fake_crud)
        provider._paypal_http = AsyncMock(return_value={"verification_status": "SUCCESS"})
        headers = {
            "paypal-auth-algo": "SHA256withRSA", "paypal-cert-url": "https://api.paypal.com/cert",
            "paypal-transmission-id": "t-1", "paypal-transmission-sig": "sig",
            "paypal-transmission-time": "2026-09-24T10:00:00Z",
        }
        params = {"service": "main", "payload": json.dumps(_event(event_type, resource)).encode("utf-8"), "headers": headers}

        first = await provider.handle_webhook(params)
        rows_after_first = [dict(r) for r in fake_crud.rows("transactions")]
        second = await provider.handle_webhook(params)

        assert first["data"].get("already_processed") is not True
        assert second["data"]["already_processed"] is True
        assert fake_crud.rows("transactions") == rows_after_first

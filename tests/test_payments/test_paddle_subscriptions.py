# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Paddle subscriptions: start, subscription webhooks, lifecycle, pause, portal, and
one-time charges on a subscription (charge_off_session). Only _paddle_http is mocked.

Field paths follow Paddle's subscription entity (current_billing_period.ends_at, next_billed_at,
items[].price.id / quantity) and transaction entity (items[].price.custom_data),
checked against developer.paddle.com on 2026-09-24.
"""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from kirak.core.context import set_request_context
from kirak.core.exceptions import KirakException
from kirak.core.manifest import PaymentsManifest
from kirak.payments.operations.payment_methods import _charge_off_session, _replay
from kirak.payments.payments import Payments
from kirak.payments.services.paddle import PaddleProvider
from kirak.core.http import GatewayUnavailable
from tests.test_payments.conftest import fake_http, fake_id

TXN_ID = "txn_01h04vsbhqc62t8hmd4z3b578c"
SUB_ID = "sub_01h04vsc0qhwtsbsxh3422wjs4"
CUSTOMER_ID = "ctm_01h04vsbmw1q7w5sbkdc6yh0b7"
CHECKOUT_URL = f"https://shop.example/pay?_ptxn={TXN_ID}"
ADMIN = {"role": "admin", "user_id": "1"}


def _provider(fake_crud, **overrides):
    config = {"name": "main", "api_key": "pdl_key", "webhook_secret": "s", **overrides}
    payments = SimpleNamespace(_kirak=fake_crud, logger=MagicMock())
    return PaddleProvider(config=config, payments=payments)


def _gateway(provider, routes):
    def catalog_price(method, path):
        """The catalog price initiate_payment reads for a price_id."""
        if (method, path) in routes or method != "GET" or not path.startswith("/prices/"):
            return None
        return {"id": path.rsplit("/", 1)[-1], "unit_price": {"amount": "1500", "currency_code": "USD"}}

    return fake_http(provider, "_paddle_http", routes, unrecorded=catalog_price)


def _paddle_error(status=400, code="bad_request"):
    return KirakException(
        f"PADDLE gateway returned {status}", code="PADDLE_ERROR", status_code=400,
        details={"status": status, "body": {"error": {"type": "request_error", "code": code, "detail": "x"}}},
    )


def _rate_limited():
    """What http.request_json raises for a 429: the call was not processed, outcome unknown."""
    return GatewayUnavailable(
        "PADDLE", "PADDLE gateway returned 429",
        details={"status": 429, "body": {"error": {"type": "request_error", "code": "too_many_requests"}}},
    )


def _row(fake_crud, **fields):
    data = {
        "user_id": "42", "payment_status": "completed", "transaction_id": TXN_ID, "amount": 1155,
        "net_amount": 1000, "currency": "USD", "payment_service": "main", "transaction_type": "subscription",
        "subscription_id": SUB_ID, "payment_email": "a@example.com", "ipn_dump": {}, **fields,
    }
    fake_crud._ids["transactions"] = fake_crud._ids.get("transactions", 0) + 1
    data["id"] = fake_id(fake_crud._ids["transactions"])
    fake_crud.rows("transactions").append(data)
    return data


def _subscription_row(fake_crud, **fields):
    data = {
        "user_id": "42", "payment_service": "main", "subscription_id": SUB_ID, "plan_id": "pri_1",
        "quantity": 1, "amount": 1155, "net_amount": 1000, "currency": "USD", "status": "active", **fields,
    }
    fake_crud._ids["subscriptions"] = fake_crud._ids.get("subscriptions", 0) + 1
    data["id"] = fake_id(fake_crud._ids["subscriptions"])
    fake_crud.rows("subscriptions").append(data)
    return data


def _sub(status="active", db_tid=None, instance="main", price_id="pri_1", quantity=1,
         ends_at="2026-10-24T10:00:00Z", next_billed_at="2026-10-24T10:00:00Z", sub_id=SUB_ID, transaction_id=None):
    custom = None if db_tid is None else {"kirak_transaction_id": str(db_tid), "kirak_instance": instance}
    period = None if ends_at is None else {"starts_at": "2026-09-24T10:00:00Z", "ends_at": ends_at}
    extra = {} if transaction_id is None else {"transaction_id": transaction_id}
    return {
        **extra,
        "id": sub_id, "status": status, "customer_id": CUSTOMER_ID, "currency_code": "USD",
        "custom_data": custom, "current_billing_period": period, "next_billed_at": next_billed_at,
        "updated_at": "2026-09-24T10:00:01Z",
        "items": [{"status": "active", "quantity": quantity, "price": {"id": price_id}}],
    }


def _sent_tag(fake_crud, tid):
    """The price custom_data charge_off_session sent for row tid (Paddle echoes it)."""
    row = next(r for r in fake_crud.rows("transactions") if r["id"] == tid)
    return {"kirak_transaction_id": str(tid), "kirak_instance": "main", "kirak_ref": row["payment_meta"]["kirak_ref"]}


def _txn(origin="subscription_charge", txn_id="txn_charge1", price_custom=None, sub_custom=None,
         grand_total="1100", earnings="950", currency="USD", unit_price="1000", subtotal="1000"):
    return {
        "id": txn_id, "status": "completed", "origin": origin, "subscription_id": SUB_ID,
        "customer_id": CUSTOMER_ID, "custom_data": sub_custom, "currency_code": currency,
        "items": [{"quantity": 1, "price": {
            "id": "pri_nc", "custom_data": price_custom, "unit_price": {"amount": unit_price, "currency_code": currency},
        }}],
        "details": {"totals": {
            "subtotal": subtotal, "grand_total": grand_total, "total": grand_total, "earnings": earnings,
            "currency_code": currency,
        }},
    }


def _event(event_type, data, event_id="evt_1"):
    return {"event_id": event_id, "event_type": event_type, "data": data}


async def _dispatch(provider, event_type, data):
    result = await provider._dispatch_event(_event(event_type, data))
    result.setdefault("event_type", event_type)
    return result


def _neutral(provider, result):
    from kirak.payments.operations.webhook import neutral_event

    if result.get("already_processed"):
        return None
    return neutral_event(provider.EVENT_MAP.get(result.get("event_type", "")))


def _charge_params(**overrides):
    return {
        "user_id": "42", "amount": 1000, "currency": "USD", "name": "Overage", "idempotency_key": "k1",
        "subscription_id": SUB_ID, "method": None, "initiated_by": {"role": "admin", "user_id": "1"}, **overrides,
    }


@pytest.fixture(autouse=True)
def _no_request():
    set_request_context(None)
    yield
    set_request_context(None)


class TestCapabilities:
    def test_subscriptions_lifecycle_pause_and_off_session(self, fake_crud):
        assert PaddleProvider.SUPPORTS_SUBSCRIPTIONS is True
        assert _provider(fake_crud).capabilities == frozenset({
            "off_session", "pause", "subscription_cancel", "subscription_lifecycle", "subscription_update",
            "subscriptions",
        })

    def test_no_saved_methods(self, fake_crud):
        from kirak.payments.providers.capabilities import SupportsPaymentMethods

        assert not isinstance(_provider(fake_crud), SupportsPaymentMethods)


class TestSubscriptionStart:
    async def test_requires_a_price_id(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.initiate_payment({
                "user_id": "42", "amount": 1000, "currency": "USD", "name": "Pro", "type": "subscription",
            })

        assert ei.value.code == "MISSING_PRICE_ID"
        assert ei.value.status_code == 400
        assert fake_crud.rows("transactions") == []
        assert calls == []

    async def test_creates_a_transaction_with_the_recurring_price(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/transactions"): {"id": TXN_ID, "checkout": {"url": CHECKOUT_URL}}})

        result = await provider.initiate_payment({
            "user_id": "42", "amount": 1000, "currency": "USD", "name": "Pro", "type": "subscription",
            "price_id": "pri_1", "quantity": 2,
        })

        [row] = fake_crud.rows("transactions")
        assert result["data"]["url"] == CHECKOUT_URL
        assert calls[0].json["items"] == [{"price_id": "pri_1", "quantity": 2}]
        assert (row["transaction_type"], row["transaction_id"]) == ("subscription", TXN_ID)

    async def test_first_completion_stores_the_subscription_id(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud, payment_status="pending", subscription_id=None)
        data = dict(_txn(origin="web", txn_id=TXN_ID, unit_price="1155", subtotal="1155",
                         sub_custom={"kirak_transaction_id": str(row["id"]), "kirak_instance": "main"}))

        result = await _dispatch(provider, "transaction.completed", data)

        stored = fake_crud.rows("transactions")[0]
        assert (stored["payment_status"], stored["subscription_id"]) == ("completed", SUB_ID)
        assert _neutral(provider, result) == "payment_completed"


class TestSubscriptionEvents:
    async def test_created_saves_the_subscriptions_row(self, fake_crud):
        provider = _provider(fake_crud)
        initial = _row(fake_crud)

        result = await _dispatch(provider, "subscription.created", _sub(quantity=2))

        [sub] = fake_crud.rows("subscriptions")
        assert (sub["user_id"], sub["payment_service"], sub["subscription_id"]) == ("42", "main", SUB_ID)
        assert (sub["plan_id"], sub["quantity"], sub["status"], sub["currency"]) == ("pri_1", 2, "active", "USD")
        assert (sub["amount"], sub["net_amount"], sub["payment_email"]) == (1155, 1000, "a@example.com")
        assert sub["expires_on"] == datetime(2026, 10, 24, 10, 0, tzinfo=timezone.utc)
        assert (result["transaction_id"], result["subscription_status"]) == (initial["id"], "active")
        assert _neutral(provider, result) == "subscription_updated"

    async def test_activated_repeat_changes_nothing(self, fake_crud):
        provider = _provider(fake_crud)
        _row(fake_crud)

        await _dispatch(provider, "subscription.created", _sub())
        again = await _dispatch(provider, "subscription.activated", _sub())

        assert len(fake_crud.rows("subscriptions")) == 1
        assert _neutral(provider, again) is None

    async def test_before_completion_binds_the_row_holding_the_creating_transaction(self, fake_crud):
        """subscription.created carries transaction_id, the Paddle transaction that
        created the subscription; only the row holding it is bound."""
        provider = _provider(fake_crud)
        initial = _row(fake_crud, payment_status="pending", subscription_id=None)

        result = await _dispatch(provider, "subscription.created", _sub(db_tid=initial["id"], transaction_id=TXN_ID))

        assert fake_crud.rows("transactions")[0]["subscription_id"] == SUB_ID
        assert len(fake_crud.rows("subscriptions")) == 1
        assert _neutral(provider, result) == "subscription_updated"

    async def test_a_named_row_holding_another_paddle_transaction_is_foreign(self, fake_crud):
        provider = _provider(fake_crud)
        initial = _row(fake_crud, payment_status="pending", subscription_id=None, transaction_id="txn_other")

        result = await _dispatch(provider, "subscription.created", _sub(db_tid=initial["id"], transaction_id=TXN_ID))

        assert result["already_processed"] is True
        assert fake_crud.rows("transactions")[0]["subscription_id"] is None
        assert fake_crud.rows("subscriptions") == []

    async def test_an_event_without_transaction_id_waits_for_the_completion(self, fake_crud):
        """Other subscription events carry no transaction_id: custom_data alone never
        binds, so the event fails and Paddle redelivers it after transaction.completed."""
        provider = _provider(fake_crud)
        initial = _row(fake_crud, payment_status="pending", subscription_id=None)

        result = await provider._dispatch_event(_event("subscription.activated", _sub(db_tid=initial["id"])))

        assert result["success"] is False
        assert fake_crud.rows("transactions")[0]["subscription_id"] is None
        assert fake_crud.rows("subscriptions") == []

    @pytest.mark.parametrize("fields, instance", [
        ({"transaction_type": "one_time"}, "main"),
        ({"payment_status": "completed"}, "main"),
        ({"subscription_id": "sub_other"}, "main"),
        ({}, "other"),
        ({"payment_service": "other"}, "main"),
    ])
    async def test_the_custom_data_fallback_is_strict(self, fake_crud, fields, instance):
        provider = _provider(fake_crud)
        initial = _row(fake_crud, **{"payment_status": "pending", "subscription_id": None, **fields})

        result = await _dispatch(
            provider, "subscription.created", _sub(db_tid=initial["id"], instance=instance, transaction_id=TXN_ID),
        )

        assert result["already_processed"] is True
        assert fake_crud.rows("subscriptions") == []
        assert fake_crud.rows("transactions")[0]["subscription_id"] == fields.get("subscription_id")

    async def test_unknown_subscription_is_foreign(self, fake_crud):
        provider = _provider(fake_crud)

        result = await _dispatch(provider, "subscription.updated", _sub())

        assert result["already_processed"] is True
        assert fake_crud.rows("subscriptions") == []

    async def test_another_instances_subscription_row_is_untouched(self, fake_crud):
        provider = _provider(fake_crud)
        _subscription_row(fake_crud, payment_service="other")

        result = await _dispatch(provider, "subscription.updated", _sub(status="paused"))

        assert result["already_processed"] is True
        assert fake_crud.rows("subscriptions")[0]["status"] == "active"

    @pytest.mark.parametrize("event_type, status, stored, neutral", [
        ("subscription.updated", "past_due", "past_due", "subscription_past_due"),
        ("subscription.past_due", "past_due", "past_due", "subscription_past_due"),
        ("subscription.paused", "paused", "paused", "subscription_updated"),
        ("subscription.updated", "trialing", "trialing", "subscription_updated"),
        ("subscription.canceled", "canceled", "canceled", "subscription_cancelled"),
        ("subscription.updated", "canceled", "canceled", "subscription_cancelled"),
    ])
    async def test_status_changes_report_by_the_new_status(self, fake_crud, event_type, status, stored, neutral):
        provider = _provider(fake_crud)
        _subscription_row(fake_crud)

        result = await _dispatch(provider, event_type, _sub(status=status, ends_at=None))

        assert fake_crud.rows("subscriptions")[0]["status"] == stored
        assert _neutral(provider, result) == neutral

    async def test_resumed_reports_updated(self, fake_crud):
        provider = _provider(fake_crud)
        _subscription_row(fake_crud, status="paused")

        result = await _dispatch(provider, "subscription.resumed", _sub())

        assert fake_crud.rows("subscriptions")[0]["status"] == "active"
        assert _neutral(provider, result) == "subscription_updated"

    async def test_canceled_is_final(self, fake_crud):
        provider = _provider(fake_crud)
        _subscription_row(fake_crud, status="canceled")

        result = await _dispatch(provider, "subscription.updated", _sub(status="active"))

        assert fake_crud.rows("subscriptions")[0]["status"] == "canceled"
        assert _neutral(provider, result) is None

    async def test_a_plan_or_quantity_change_is_reported(self, fake_crud):
        provider = _provider(fake_crud)
        _subscription_row(fake_crud)

        result = await _dispatch(provider, "subscription.updated", _sub(price_id="pri_2", quantity=3))

        sub = fake_crud.rows("subscriptions")[0]
        assert (sub["plan_id"], sub["quantity"]) == ("pri_2", 3)
        assert _neutral(provider, result) == "subscription_updated"

    async def test_a_new_period_alone_is_written_without_an_event(self, fake_crud):
        provider = _provider(fake_crud)
        _subscription_row(fake_crud)

        result = await _dispatch(provider, "subscription.updated", _sub(ends_at="2026-11-24T10:00:00Z"))

        assert fake_crud.rows("subscriptions")[0]["expires_on"] == datetime(2026, 11, 24, 10, 0, tzinfo=timezone.utc)
        assert _neutral(provider, result) is None

    async def test_expires_on_falls_back_to_next_billed_at(self, fake_crud):
        provider = _provider(fake_crud)
        _row(fake_crud)

        await _dispatch(provider, "subscription.created", _sub(ends_at=None, next_billed_at="2026-12-01T00:00:00Z"))

        assert fake_crud.rows("subscriptions")[0]["expires_on"] == datetime(2026, 12, 1, tzinfo=timezone.utc)

    async def test_an_unreadable_date_is_logged_and_ignored(self, fake_crud):
        provider = _provider(fake_crud)
        _row(fake_crud)

        result = await _dispatch(provider, "subscription.created", _sub(ends_at="not a date", next_billed_at=None))

        assert fake_crud.rows("subscriptions")[0]["expires_on"] is None
        assert _neutral(provider, result) == "subscription_updated"
        provider.logger.warning.assert_called()

    async def test_z_dates_parse_without_python_311(self, fake_crud, monkeypatch):
        """fromisoformat accepts "Z" only from Python 3.11; the provider rewrites it."""
        import kirak.payments.services.paddle as paddle_module

        class _OldDatetime(datetime):
            @classmethod
            def fromisoformat(cls, value):
                if value.endswith("Z"):
                    raise ValueError("Invalid isoformat string")
                return datetime.fromisoformat(value)

        monkeypatch.setattr(paddle_module, "datetime", _OldDatetime)
        provider = _provider(fake_crud)
        _row(fake_crud)

        await _dispatch(provider, "subscription.created", _sub())

        assert fake_crud.rows("subscriptions")[0]["expires_on"] == datetime(2026, 10, 24, 10, 0, tzinfo=timezone.utc)


class TestRenewalAndUpdateCharges:
    async def test_a_renewal_updates_the_subscription_amount(self, fake_crud):
        provider = _provider(fake_crud)
        _row(fake_crud)
        _subscription_row(fake_crud)

        result = await _dispatch(provider, "transaction.completed", _txn(origin="subscription_recurring", txn_id="txn_r1"))

        sub = fake_crud.rows("subscriptions")[0]
        assert (sub["amount"], sub["net_amount"]) == (1100, 950)
        assert _neutral(provider, result) == "subscription_renewed"

    async def test_a_plan_change_charge_is_recorded_without_an_event(self, fake_crud):
        provider = _provider(fake_crud)
        _row(fake_crud)
        data = _txn(origin="subscription_update", txn_id="txn_u1")

        first = await _dispatch(provider, "transaction.completed", data)
        again = await _dispatch(provider, "transaction.completed", data)

        rows = fake_crud.rows("transactions")
        assert len(rows) == 2
        assert (rows[1]["transaction_type"], rows[1]["transaction_id"], rows[1]["amount"]) == (
            "subscription_update", "txn_u1", 1100,
        )
        assert rows[1]["payment_status"] == "completed"
        assert _neutral(provider, first) is None
        assert again["already_processed"] is True

    async def test_a_payment_method_change_is_acknowledged(self, fake_crud):
        provider = _provider(fake_crud)
        _row(fake_crud)

        result = await _dispatch(provider, "transaction.completed", _txn(origin="subscription_payment_method_change"))

        assert result["already_processed"] is True
        assert len(fake_crud.rows("transactions")) == 1


class TestLifecycle:
    @pytest.mark.parametrize("at_period_end, effective_from", [(False, "immediately"), (True, "next_billing_period")])
    async def test_cancel(self, fake_crud, at_period_end, effective_from):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", f"/subscriptions/{SUB_ID}/cancel"): _sub(status="canceled")})

        result = await provider.cancel_subscription({"subscription_id": SUB_ID, "at_period_end": at_period_end})

        assert calls[0].json == {"effective_from": effective_from}
        assert result["data"]["subscription_id"] == SUB_ID
        assert result["data"]["status"] == "canceled"
        assert fake_crud.rows("subscriptions") == []

    async def test_update_keeps_the_stored_quantity_and_prorates_immediately(self, fake_crud):
        provider = _provider(fake_crud)
        _subscription_row(fake_crud, quantity=3)
        calls = _gateway(provider, {("PATCH", f"/subscriptions/{SUB_ID}"): _sub(price_id="pri_2", quantity=3)})

        result = await provider.update_subscription({"subscription_id": SUB_ID, "new_plan_id": "pri_2"})

        assert calls[0].json == {
            "items": [{"price_id": "pri_2", "quantity": 3}], "proration_billing_mode": "prorated_immediately",
        }
        assert result["data"] == {"subscription_id": SUB_ID, "plan_id": "pri_2", "status": "active"}

    async def test_update_with_quantity_and_mode(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("PATCH", f"/subscriptions/{SUB_ID}"): _sub()})

        await provider.update_subscription({
            "subscription_id": SUB_ID, "new_plan_id": "pri_2", "quantity": 5,
            "proration_billing_mode": "full_next_billing_period",
        })

        assert calls[0].json == {
            "items": [{"price_id": "pri_2", "quantity": 5}], "proration_billing_mode": "full_next_billing_period",
        }

    async def test_update_rejects_an_unknown_mode(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.update_subscription({
                "subscription_id": SUB_ID, "new_plan_id": "pri_2", "proration_billing_mode": "sometimes",
            })

        assert ei.value.code == "INVALID_PRORATION_BILLING_MODE"
        assert calls == []

    @pytest.mark.parametrize("at_period_end, effective_from", [(False, "immediately"), (True, "next_billing_period")])
    async def test_pause(self, fake_crud, at_period_end, effective_from):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", f"/subscriptions/{SUB_ID}/pause"): _sub(status="paused")})

        result = await provider.pause_subscription({"subscription_id": SUB_ID, "at_period_end": at_period_end})

        assert calls[0].json == {"effective_from": effective_from}
        assert result["data"]["status"] == "paused"

    async def test_resume(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {
            ("GET", f"/subscriptions/{SUB_ID}"): _sub(status="paused"),
            ("POST", f"/subscriptions/{SUB_ID}/resume"): _sub(),
        })

        result = await provider.resume_subscription({"subscription_id": SUB_ID})

        assert calls[1].json == {"effective_from": "immediately"}
        assert result["data"] == {"subscription_id": SUB_ID, "status": "active", "undid": ["pause"]}

    async def test_resume_removes_a_scheduled_cancel(self, fake_crud):
        # One operation keeps the subscription going; Paddle removes a scheduled change with null.
        provider = _provider(fake_crud)
        _subscription_row(fake_crud, cancel_at_period_end=True)
        calls = _gateway(provider, {
            ("GET", f"/subscriptions/{SUB_ID}"): {**_sub(), "scheduled_change": {"action": "cancel"}},
            ("PATCH", f"/subscriptions/{SUB_ID}"): _sub(),
        })

        result = await provider.resume_subscription({"subscription_id": SUB_ID})

        assert (calls[1].method, calls[1].json) == ("PATCH", {"scheduled_change": None})
        assert result["data"]["undid"] == ["scheduled_cancel"]
        assert fake_crud.rows("subscriptions")[0]["cancel_at_period_end"] is False

    async def test_resume_of_a_running_subscription_changes_nothing(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("GET", f"/subscriptions/{SUB_ID}"): _sub()})

        result = await provider.resume_subscription({"subscription_id": SUB_ID})

        assert [c.method for c in calls] == ["GET"] and result["data"]["undid"] == []

    async def test_resume_of_a_canceled_subscription_is_refused(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/subscriptions/{SUB_ID}"): _sub(status="canceled")})

        with pytest.raises(KirakException) as ei:
            await provider.resume_subscription({"subscription_id": SUB_ID})

        assert ei.value.code == "SUBSCRIPTION_ENDED"

    async def test_a_cancel_at_period_end_is_recorded(self, fake_crud):
        provider = _provider(fake_crud)
        _subscription_row(fake_crud)
        _gateway(provider, {("POST", f"/subscriptions/{SUB_ID}/cancel"): {**_sub(), "scheduled_change": {"action": "cancel"}}})

        await provider.cancel_subscription({"subscription_id": SUB_ID, "at_period_end": True})

        assert fake_crud.rows("subscriptions")[0]["cancel_at_period_end"] is True

    async def test_the_subscription_event_reads_the_scheduled_cancel(self, fake_crud):
        provider = _provider(fake_crud)
        _subscription_row(fake_crud)

        await _dispatch(provider, "subscription.updated", {**_sub(), "scheduled_change": {"action": "cancel"}})
        assert fake_crud.rows("subscriptions")[0]["cancel_at_period_end"] is True
        await _dispatch(provider, "subscription.updated", {**_sub(), "scheduled_change": None})
        assert fake_crud.rows("subscriptions")[0]["cancel_at_period_end"] is False


class TestPortal:
    async def test_portal_session_for_the_users_subscription(self, fake_crud):
        provider = _provider(fake_crud)
        _subscription_row(fake_crud)
        calls = _gateway(provider, {
            ("GET", f"/subscriptions/{SUB_ID}"): _sub(),
            ("POST", f"/customers/{CUSTOMER_ID}/portal-sessions"): {"id": "cpls_1", "urls": {
                "general": {"overview": "https://customer-portal.paddle.com/cpl_1?token=t"},
                "subscriptions": [{
                    "id": SUB_ID, "cancel_subscription": "https://portal/cancel",
                    "update_subscription_payment_method": "https://portal/pm",
                }],
            }},
        })

        result = await provider.get_billing_portal({"user_id": "42"})

        assert calls[1].json == {"subscription_ids": [SUB_ID]}
        assert result["data"] == {
            "portal_url": "https://customer-portal.paddle.com/cpl_1?token=t", "subscription_id": SUB_ID,
            "cancel_url": "https://portal/cancel", "update_payment_method_url": "https://portal/pm",
        }

    @pytest.mark.parametrize("fields", [{"status": "canceled"}, {"payment_service": "other"}, {"user_id": "7"}])
    async def test_no_usable_subscription_is_404(self, fake_crud, fields):
        provider = _provider(fake_crud)
        _subscription_row(fake_crud, **fields)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.get_billing_portal({"user_id": "42"})

        assert ei.value.code == "NO_ACTIVE_SUBSCRIPTION"
        assert ei.value.status_code == 404
        assert calls == []


CHARGE_PATH = ("POST", f"/subscriptions/{SUB_ID}/charge")


class TestChargeOffSession:
    @pytest.mark.parametrize("params, fields", [
        ({"subscription_id": None}, {}),
        ({}, {"status": "canceled"}),
        ({}, {"status": "past_due"}),
        ({}, {"user_id": "7"}),
        ({}, {"payment_service": "other"}),
        ({"subscription_id": "sub_unknown"}, {}),
    ])
    async def test_needs_an_active_subscription_of_the_user(self, fake_crud, params, fields):
        provider = _provider(fake_crud)
        _subscription_row(fake_crud, **fields)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.charge_off_session(_charge_params(**params))

        assert ei.value.code == "NOT_SUPPORTED"
        assert ei.value.status_code == 501
        assert "active subscription" in ei.value.message
        assert fake_crud.rows("transactions") == []
        assert calls == []

    async def test_charges_the_subscription_with_a_tagged_price(self, fake_crud):
        provider = _provider(fake_crud)
        _subscription_row(fake_crud)
        calls = _gateway(provider, {CHARGE_PATH: _sub()})

        result = await provider.charge_off_session(_charge_params(description="Overage September"))

        [row] = fake_crud.rows("transactions")
        assert calls[0].json == {
            "effective_from": "immediately",
            "on_payment_failure": "prevent_change",
            "items": [{
                "quantity": 1,
                "price": {
                    "description": "Overage September",
                    "unit_price": {"amount": "1000", "currency_code": "USD"},
                    "product": {"name": "Overage", "tax_category": "standard"},
                    "custom_data": {
                        "kirak_transaction_id": str(row["id"]), "kirak_instance": "main",
                        "kirak_ref": row["payment_meta"]["kirak_ref"],
                    },
                },
            }],
        }
        assert result["data"] == {"transaction_id": row["id"], "status": "processing", "gateway_payment_id": None}
        assert (row["transaction_type"], row["payment_status"]) == ("off_session", "processing")
        assert row["payment_meta"]["subscription_id"] == SUB_ID
        assert row["payment_meta"]["payment_method_id"] is None

    async def test_a_refusal_fails_with_paddles_code(self, fake_crud):
        provider = _provider(fake_crud)
        _subscription_row(fake_crud)
        _gateway(provider, {CHARGE_PATH: _paddle_error(code="subscription_payment_declined")})

        result = await provider.charge_off_session(_charge_params())

        [row] = fake_crud.rows("transactions")
        assert result["data"]["status"] == "failed"
        assert result["data"]["decline_code"] == "subscription_payment_declined"
        assert row["payment_status"] == "failed"
        assert _replay(row)["data"]["decline_code"] == "subscription_payment_declined"

    @pytest.mark.parametrize("error", [
        GatewayUnavailable("PADDLE", "PADDLE request timed out"),
        _rate_limited(),
    ])
    async def test_an_unknown_outcome_is_processing(self, fake_crud, error):
        provider = _provider(fake_crud)
        _subscription_row(fake_crud)
        _gateway(provider, {CHARGE_PATH: error})

        result = await provider.charge_off_session(_charge_params())

        [row] = fake_crud.rows("transactions")
        assert result["data"]["status"] == "processing"
        assert (row["payment_status"], row["ipn_dump"]["outcome"]) == ("processing", "unknown")

    async def test_an_unrepresentable_amount_saves_nothing(self, fake_crud):
        provider = _provider(fake_crud)
        _subscription_row(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException):
            await provider.charge_off_session(_charge_params(currency="XYZ"))

        assert fake_crud.rows("transactions") == []
        assert calls == []

    async def test_the_charge_webhook_completes_the_row_once(self, fake_crud):
        provider = _provider(fake_crud)
        initial = _row(fake_crud)
        _subscription_row(fake_crud)
        _gateway(provider, {CHARGE_PATH: _sub()})
        charged = await provider.charge_off_session(_charge_params())
        tid = charged["data"]["transaction_id"]
        data = _txn(
            price_custom=_sent_tag(fake_crud, tid),
            sub_custom={"kirak_transaction_id": str(initial["id"]), "kirak_instance": "main"},
        )

        first = await _dispatch(provider, "transaction.completed", data)
        again = await _dispatch(provider, "transaction.completed", data)

        rows = {r["id"]: r for r in fake_crud.rows("transactions")}
        assert (rows[tid]["payment_status"], rows[tid]["transaction_id"]) == ("completed", "txn_charge1")
        assert (rows[tid]["amount"], rows[tid]["net_amount"]) == (1100, 950)
        assert rows[initial["id"]]["transaction_id"] == TXN_ID
        assert first["transaction_id"] == tid
        assert _neutral(provider, first) == "payment_completed"
        assert again["already_processed"] is True
        assert _replay(rows[tid])["data"]["gateway_payment_id"] == "txn_charge1"

    async def test_a_tax_inclusive_charge_completes(self, fake_crud):
        # Sandbox: a 700 charge at a tax-inclusive price is subtotal 593 + tax 107.
        provider = _provider(fake_crud)
        _row(fake_crud)
        _subscription_row(fake_crud)
        _gateway(provider, {CHARGE_PATH: _sub()})
        charged = await provider.charge_off_session(_charge_params())
        tid = charged["data"]["transaction_id"]

        await _dispatch(provider, "transaction.completed", _txn(
            price_custom=_sent_tag(fake_crud, tid), grand_total="1000", subtotal="847",
        ))

        row = next(r for r in fake_crud.rows("transactions") if r["id"] == tid)
        assert row["payment_status"] == "completed"

    async def test_a_charge_of_another_amount_is_not_completed(self, fake_crud):
        # An off-session charge is checked like a checkout.
        provider = _provider(fake_crud)
        _row(fake_crud)
        _subscription_row(fake_crud)
        _gateway(provider, {CHARGE_PATH: _sub()})
        charged = await provider.charge_off_session(_charge_params())
        tid = charged["data"]["transaction_id"]

        result = await _dispatch(provider, "transaction.completed", _txn(
            price_custom=_sent_tag(fake_crud, tid), unit_price="900", subtotal="900",
        ))

        row = next(r for r in fake_crud.rows("transactions") if r["id"] == tid)
        assert (row["payment_status"], row["transaction_id"]) == ("amount_mismatch", "txn_charge1")
        assert (result["expected_amount"], result["paid_amount"]) == (1000, 900)
        assert result["event_type"] == "kirak.payment_amount_mismatch"

    async def test_a_charge_tag_on_another_subscription_is_foreign(self, fake_crud):
        provider = _provider(fake_crud)
        _subscription_row(fake_crud)
        _gateway(provider, {CHARGE_PATH: _sub()})
        charged = await provider.charge_off_session(_charge_params())
        tid = charged["data"]["transaction_id"]
        data = dict(
            _txn(price_custom=_sent_tag(fake_crud, tid)),
            subscription_id="sub_other",
        )

        result = await _dispatch(provider, "transaction.completed", data)

        assert result["already_processed"] is True
        [row] = fake_crud.rows("transactions")
        assert (row["payment_status"], row.get("transaction_id")) == ("processing", None)

    async def test_a_canceled_charge_after_an_unknown_outcome_fails(self, fake_crud):
        provider = _provider(fake_crud)
        _subscription_row(fake_crud)
        _gateway(provider, {CHARGE_PATH: GatewayUnavailable("PADDLE", "PADDLE request timed out")})
        charged = await provider.charge_off_session(_charge_params())
        tid = charged["data"]["transaction_id"]
        data = dict(_txn(price_custom=_sent_tag(fake_crud, tid)), status="canceled")

        first = await _dispatch(provider, "transaction.canceled", data)
        again = await _dispatch(provider, "transaction.canceled", data)

        [row] = fake_crud.rows("transactions")
        assert (row["payment_status"], row["transaction_id"]) == ("failed", "txn_charge1")
        assert first["transaction_id"] == tid
        assert _neutral(provider, first) == "payment_failed"
        assert _neutral(provider, again) is None
        assert _replay(row)["data"]["status"] == "failed"

    async def test_a_canceled_charge_never_downgrades_a_completed_one(self, fake_crud):
        provider = _provider(fake_crud)
        _subscription_row(fake_crud)
        _gateway(provider, {CHARGE_PATH: _sub()})
        charged = await provider.charge_off_session(_charge_params())
        tag = _sent_tag(fake_crud, charged["data"]["transaction_id"])
        await _dispatch(provider, "transaction.completed", _txn(price_custom=tag))

        result = await _dispatch(provider, "transaction.canceled", dict(_txn(price_custom=tag), status="canceled"))

        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"
        assert _neutral(provider, result) is None

    @pytest.mark.parametrize("price_custom", [
        None,
        {"kirak_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "kirak_instance": "other"},
        {"kirak_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "kirak_instance": "main"},
    ])
    async def test_an_untagged_or_foreign_charge_is_ignored(self, fake_crud, price_custom):
        """The last case names the initial (non off_session) row: never completed by a charge."""
        provider = _provider(fake_crud)
        _row(fake_crud, payment_status="pending", transaction_id=None)

        result = await _dispatch(provider, "transaction.completed", _txn(
            price_custom=price_custom, sub_custom={"kirak_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "kirak_instance": "main"},
        ))

        assert result["already_processed"] is True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"


def _module(fake_crud, provider):
    manifest = PaymentsManifest(require_auth=True)
    module = Payments(kirak_instance=SimpleNamespace(manifest=SimpleNamespace(payments=manifest)))
    module._kirak = fake_crud
    module._get_provider = lambda name=None: provider
    return module


class TestChargeOperation:
    """charge_off_session reaches a provider that charges without a saved method."""

    async def test_charges_through_the_operation_without_a_saved_method(self, fake_crud):
        provider = _provider(fake_crud)
        _subscription_row(fake_crud)
        calls = _gateway(provider, {CHARGE_PATH: _sub()})
        module = _module(fake_crud, provider)
        params = {
            "user_id": "42", "amount": 1000, "currency": "usd", "name": "Overage", "idempotency_key": "k1",
            "provider": "main", "subscription_id": SUB_ID,
        }

        first = await _charge_off_session(module, "payments", dict(params), ADMIN)
        second = await _charge_off_session(module, "payments", dict(params), ADMIN)

        assert first["data"]["status"] == "processing"
        assert second["data"]["transaction_id"] == first["data"]["transaction_id"]
        assert len(calls) == 1
        [row] = fake_crud.rows("transactions")
        assert row["idempotency_key"] == "k1"

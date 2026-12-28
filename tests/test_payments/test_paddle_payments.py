# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Paddle one-time payments, completion, renewals, refunds (adjustments) and
chargebacks. Only the _paddle_http seam is mocked.

Request bodies and event payloads follow the field paths of Paddle's
API reference and its
create-transaction-adjustments guide (partial refund items come from
transaction.details.line_items[].id).
"""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from kirak.core.exceptions import KirakException
from kirak.payments.services.paddle import PaddleProvider
from kirak.core.http import GatewayUnavailable
from tests.test_payments.conftest import fake_http, fake_id

TXN_ID = "txn_01h04vsbhqc62t8hmd4z3b578c"
SUB_ID = "sub_01h04vsc0qhwtsbsxh3422wjs4"
ADJ_ID = "adj_01h04vt4nnbg2bvwzvtsnmh7k4"
ITEM_ID = "txnitm_01h04vsbmw1q7w5sbkdc6yh0b7"
CHECKOUT_URL = f"https://shop.example/pay?_ptxn={TXN_ID}"


def _provider(fake_crud, **overrides):
    config = {"name": "main", "api_key": "pdl_key", "webhook_secret": "s", **overrides}
    payments = SimpleNamespace(_kirak=fake_crud, logger=MagicMock())
    return PaddleProvider(config=config, payments=payments)


def _gateway(provider, routes):
    def catalog_price(method, path):
        """The catalog price initiate_payment reads for a price_id."""
        if (method, path) in routes or method != "GET" or not path.startswith("/prices/"):
            return None
        return {"id": path.rsplit("/", 1)[-1], "unit_price": {"amount": "1050", "currency_code": "USD"}}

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


def _created(url=CHECKOUT_URL):
    return {"id": TXN_ID, "status": "ready", "checkout": {"url": url}}


def _params(**overrides):
    return {"user_id": "42", "amount": 1050, "currency": "USD", "name": "Pro Plan", "type": "one_time", **overrides}


def _row(fake_crud, **fields):
    data = {
        "user_id": "42", "payment_status": "pending", "transaction_id": TXN_ID, "amount": 1050,
        "net_amount": 1050, "currency": "USD", "payment_service": "main", "transaction_type": "one_time",
        "ipn_dump": {}, **fields,
    }
    fake_crud._ids["transactions"] = fake_crud._ids.get("transactions", 0) + 1
    data["id"] = fake_id(fake_crud._ids["transactions"])
    fake_crud.rows("transactions").append(data)
    return data


def _txn(db_tid=None, origin="web", txn_id=TXN_ID, grand_total="1155", earnings="1000", currency="USD",
         instance="main", subscription_id=None, status="completed", subtotal="1050", unit_price="1050", quantity=1):
    custom = None if db_tid is None else {"kirak_transaction_id": str(db_tid), "kirak_instance": instance}
    return {
        "id": txn_id, "status": status, "origin": origin, "subscription_id": subscription_id,
        "customer_id": "ctm_01", "custom_data": custom, "currency_code": currency,
        "items": [{"quantity": quantity, "price": {"unit_price": {"amount": unit_price, "currency_code": currency}}}],
        "details": {"totals": {
            "subtotal": subtotal, "tax": "105", "total": grand_total, "grand_total": grand_total,
            "fee": "55", "earnings": earnings, "currency_code": currency,
        }},
    }


def _adjustment(action="refund", status="pending_approval", total="1155", currency="USD", adj_id=ADJ_ID,
                txn_id=TXN_ID):
    return {
        "id": adj_id, "action": action, "status": status, "transaction_id": txn_id, "subscription_id": None,
        "currency_code": currency, "totals": {"subtotal": "1050", "tax": "105", "total": total, "currency_code": currency},
    }


def _event(event_type, data, event_id="evt_1"):
    return {"event_id": event_id, "event_type": event_type, "data": data}


def _neutral(provider, result):
    from kirak.payments.operations.webhook import neutral_event

    if result.get("already_processed"):
        return None
    return neutral_event(provider.EVENT_MAP.get(result.get("event_type", "")))


async def _dispatch(provider, event_type, data):
    result = await provider._dispatch_event(_event(event_type, data))
    result.setdefault("event_type", event_type)
    return result


class TestInitiatePayment:
    async def test_ad_hoc_price_body_and_checkout_url(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/transactions"): _created()})

        result = await provider.initiate_payment(_params())

        [row] = fake_crud.rows("transactions")
        assert result["data"] == {
            "url": CHECKOUT_URL, "paddle_transaction_id": TXN_ID, "transaction_id": row["id"],
            "reference": row["payment_meta"]["kirak_ref"],
        }
        [call] = calls
        assert call.json == {
            "items": [{
                "quantity": 1,
                "price": {
                    "description": "Pro Plan",
                    "unit_price": {"amount": "1050", "currency_code": "USD"},
                    "product": {"name": "Pro Plan", "tax_category": "standard"},
                },
            }],
            "custom_data": {
                "kirak_transaction_id": str(row["id"]), "kirak_instance": "main", "kirak_ref": row["payment_meta"]["kirak_ref"],
            },
        }
        assert (row["transaction_id"], row["payment_status"], row["currency"]) == (TXN_ID, "pending", "USD")
        assert (row["amount"], row["payment_service"]) == (1050, "main")

    async def test_price_id_body(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/transactions"): _created()})

        await provider.initiate_payment(_params(price_id="pri_01", quantity=3))

        [row] = fake_crud.rows("transactions")
        assert calls[0].json == {
            "items": [{"price_id": "pri_01", "quantity": 3}],
            "custom_data": {
                "kirak_transaction_id": str(row["id"]), "kirak_instance": "main", "kirak_ref": row["payment_meta"]["kirak_ref"],
            },
        }

    async def test_ad_hoc_price_charges_the_unit_amount_times_quantity(self, fake_crud):
        """amount is the unit price, as with Stripe: Paddle bills unit_price x quantity."""
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/transactions"): _created()})

        await provider.initiate_payment(_params(amount=1050, quantity=3))

        [item] = calls[0].json["items"]
        assert item["quantity"] == 3
        assert item["price"]["unit_price"] == {"amount": "1050", "currency_code": "USD"}
        [row] = fake_crud.rows("transactions")
        assert (row["amount"], row["quantity"]) == (1050, 3)

    async def test_description_and_tax_category_config(self, fake_crud):
        provider = _provider(fake_crud, default_tax_category="saas")
        calls = _gateway(provider, {("POST", "/transactions"): _created()})

        await provider.initiate_payment(_params(description="Pro Plan, one year"))

        price = calls[0].json["items"][0]["price"]
        assert price["description"] == "Pro Plan, one year"
        assert price["product"] == {"name": "Pro Plan", "tax_category": "saas"}

    async def test_checkout_url_config_is_sent(self, fake_crud):
        provider = _provider(fake_crud, checkout_url="https://pay.shop.example/checkout")
        calls = _gateway(provider, {("POST", "/transactions"): _created()})

        await provider.initiate_payment(_params())

        assert calls[0].json["checkout"] == {"url": "https://pay.shop.example/checkout"}

    @pytest.mark.parametrize("amount, currency", [(1000, "JPY"), (5, "USD"), (123456, "KRW")])
    async def test_amount_is_a_minor_unit_string(self, fake_crud, amount, currency):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/transactions"): _created()})

        await provider.initiate_payment(_params(amount=amount, currency=currency))

        assert calls[0].json["items"][0]["price"]["unit_price"] == {"amount": str(amount), "currency_code": currency}

    async def test_null_checkout_url_is_a_configuration_error(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {("POST", "/transactions"): {"id": TXN_ID, "status": "ready", "checkout": {"url": None}}})

        with pytest.raises(KirakException) as ei:
            await provider.initiate_payment(_params())

        assert ei.value.code == "PADDLE_CHECKOUT_NOT_CONFIGURED"
        assert ei.value.status_code == 500
        assert "docs/modules/payments/paddle.md" in ei.value.message
        [row] = fake_crud.rows("transactions")
        assert row["transaction_id"] == TXN_ID
        assert row["payment_status"] == "failed"

    async def test_missing_checkout_object_is_the_same_error(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {("POST", "/transactions"): {"id": TXN_ID, "status": "ready"}})

        with pytest.raises(KirakException) as ei:
            await provider.initiate_payment(_params())

        assert ei.value.code == "PADDLE_CHECKOUT_NOT_CONFIGURED"

    async def test_a_4xx_marks_the_row_failed(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {("POST", "/transactions"): _paddle_error()})

        with pytest.raises(KirakException) as ei:
            await provider.initiate_payment(_params())

        assert ei.value.code == "PADDLE_ERROR"
        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "failed"

    @pytest.mark.parametrize("error", [
        GatewayUnavailable("PADDLE", "PADDLE request timed out"),
        _rate_limited(),
    ])
    async def test_an_unknown_outcome_marks_the_row_failed(self, fake_crud, error):
        provider = _provider(fake_crud)
        _gateway(provider, {("POST", "/transactions"): error})

        with pytest.raises(GatewayUnavailable):
            await provider.initiate_payment(_params())

        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "failed"  # The buyer never got the checkout

    async def test_a_retry_after_an_unknown_outcome_makes_an_independent_row(self, fake_crud):
        """Paddle takes no idempotency key: each attempt saves its own row and names it in
        custom_data, so whichever Paddle transaction is paid completes only its own row."""
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/transactions"): [
            GatewayUnavailable("PADDLE", "PADDLE request timed out"), _created(),
        ]})

        with pytest.raises(GatewayUnavailable):
            await provider.initiate_payment(_params())
        await provider.initiate_payment(_params())

        first, second = fake_crud.rows("transactions")
        assert (first["payment_status"], first.get("transaction_id")) == ("failed", None)
        assert (second["payment_status"], second["transaction_id"]) == ("pending", TXN_ID)
        assert [c.json["custom_data"]["kirak_transaction_id"] for c in calls] == [str(first["id"]), str(second["id"])]

        # The first attempt's transaction did exist at Paddle and was paid.
        await _dispatch(provider, "transaction.completed", dict(_txn(txn_id="txn_first"), custom_data=calls[0].json["custom_data"]))

        first, second = fake_crud.rows("transactions")
        assert (first["payment_status"], first["transaction_id"]) == ("completed", "txn_first")
        assert second["payment_status"] == "pending"

    async def test_custom_data_of_another_database_is_foreign(self, fake_crud):
        """Another Kirak database on the same Paddle account tags its transactions with
        its own row ids and, often, the same instance name; only kirak_ref differs."""
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/transactions"): GatewayUnavailable("PADDLE", "timed out")})
        with pytest.raises(GatewayUnavailable):
            await provider.initiate_payment(_params())
        sent = calls[0].json["custom_data"]
        other = dict(sent, kirak_ref="kirak-" + "0" * 32)

        await _dispatch(provider, "transaction.completed", dict(_txn(txn_id="txn_other_db"), custom_data=other))

        [row] = fake_crud.rows("transactions")
        assert (row["payment_status"], row.get("transaction_id")) == ("failed", None)
        await _dispatch(provider, "transaction.completed", dict(_txn(txn_id="txn_ours"), custom_data=sent))
        assert (row["payment_status"], row["transaction_id"]) == ("completed", "txn_ours")

    async def test_unsupported_currency_saves_nothing(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.initiate_payment(_params(currency="XYZ"))

        assert ei.value.code == "UNSUPPORTED_CURRENCY"
        assert fake_crud.rows("transactions") == []
        assert calls == []

    async def test_subscriptions_are_supported(self):
        assert PaddleProvider.SUPPORTS_SUBSCRIPTIONS is True


class TestVerifyPayment:
    async def test_reads_the_transaction_without_completing(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud)
        _gateway(provider, {("GET", f"/transactions/{TXN_ID}"): _txn(row["id"])})

        result = await provider.verify_payment({"payment_id": TXN_ID})

        assert result["data"] == {
            "transaction_id": row["id"], "paddle_transaction_id": TXN_ID, "paddle_status": "completed",
            "status": "pending",
        }
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_unknown_transaction_is_not_found(self, fake_crud):
        provider = _provider(fake_crud)
        _row(fake_crud, payment_service="other")
        _gateway(provider, {("GET", f"/transactions/{TXN_ID}"): _txn()})

        with pytest.raises(KirakException) as ei:
            await provider.verify_payment({"payment_id": TXN_ID})

        assert ei.value.code == "TRANSACTION_NOT_FOUND"


class TestCompletion:
    async def test_completes_once_with_grand_total_earnings_and_currency(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud)

        first = await _dispatch(provider, "transaction.completed", _txn(row["id"]))
        second = await _dispatch(provider, "transaction.completed", _txn(row["id"]))

        stored = fake_crud.rows("transactions")[0]
        assert stored["payment_status"] == "completed"
        assert (stored["amount"], stored["net_amount"], stored["currency"]) == (1155, 1000, "USD")
        assert first["transaction_id"] == row["id"]
        assert (first["amount"], first["currency"], first["user_id"]) == (1155, "USD", "42")
        assert _neutral(provider, first) == "payment_completed"
        assert second["already_processed"] is True
        assert _neutral(provider, second) is None

    async def test_a_tax_inclusive_price_completes(self, fake_crud):
        # The subtotal excludes the tax a tax-inclusive price contains (sandbox: 700 ->
        # subtotal 593 + tax 107); the price itself is what the row asked for.
        provider = _provider(fake_crud)
        row = _row(fake_crud)

        await _dispatch(provider, "transaction.completed", _txn(row["id"], grand_total="1050", subtotal="890"))

        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_a_checkout_billing_another_price_is_not_completed(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud)

        result = await _dispatch(provider, "transaction.completed", _txn(row["id"], subtotal="900", unit_price="900"))

        assert fake_crud.rows("transactions")[0]["payment_status"] == "amount_mismatch"
        assert (result["expected_amount"], result["paid_amount"]) == (1050, 900)
        assert result["event_type"] == "kirak.payment_amount_mismatch"

    async def test_completion_of_several_units_keeps_amount_times_quantity_the_total(self, fake_crud):
        """The grand total covers every unit, so the row becomes 1 x grand total; the
        quantity ordered stays in ipn_dump. Refunds then compare to that total."""
        provider = _provider(fake_crud)
        _row(fake_crud, quantity=3)

        await _dispatch(provider, "transaction.completed", _txn(1, grand_total="3465", earnings="3000", subtotal="3150", quantity=3))

        stored = fake_crud.rows("transactions")[0]
        assert (stored["amount"], stored["quantity"], stored["ipn_dump"]["quantity"]) == (3465, 1, 3)
        await _dispatch(provider, "adjustment.updated", _adjustment(status="approved", total="1155", adj_id="adj_1"))
        assert stored["payment_status"] == "partially_refunded"
        await _dispatch(provider, "adjustment.updated", _adjustment(status="approved", total="2310", adj_id="adj_2"))
        assert stored["payment_status"] == "refunded"

    async def test_an_unknown_currency_keeps_the_gateway_amount(self, fake_crud):
        """BGN left ISO 4217: a row made before the upgrade still completes."""
        provider = _provider(fake_crud)
        row = _row(fake_crud, currency="BGN")

        result = await _dispatch(provider, "transaction.completed", _txn(row["id"], currency="BGN"))

        stored = fake_crud.rows("transactions")[0]
        assert (stored["payment_status"], stored["amount"], stored["currency"]) == ("completed", 1155, "BGN")
        assert _neutral(provider, result) == "payment_completed"
        await _dispatch(provider, "adjustment.updated", _adjustment(status="approved", currency="BGN"))
        assert stored["payment_status"] == "refunded"

    async def test_zero_decimal_currency(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud, currency="JPY", amount=1000)

        await _dispatch(provider, "transaction.completed", _txn(row["id"], grand_total="1100", earnings="950", currency="JPY", subtotal="1000", unit_price="1000"))

        stored = fake_crud.rows("transactions")[0]
        assert (stored["amount"], stored["net_amount"], stored["currency"]) == (1100, 950, "JPY")

    async def test_stores_the_subscription_id(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud)

        await _dispatch(provider, "transaction.completed", _txn(row["id"], subscription_id=SUB_ID))

        assert fake_crud.rows("transactions")[0]["subscription_id"] == SUB_ID

    async def test_the_paddle_id_wins_over_custom_data(self, fake_crud):
        provider = _provider(fake_crud)
        orphan = _row(fake_crud, transaction_id=None)
        owner = _row(fake_crud)

        await _dispatch(provider, "transaction.completed", _txn(orphan["id"]))

        rows = {r["id"]: r for r in fake_crud.rows("transactions")}
        assert rows[owner["id"]]["payment_status"] == "completed"
        assert rows[orphan["id"]]["payment_status"] == "pending"

    async def test_custom_data_is_the_fallback_for_a_row_without_a_paddle_id(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud, transaction_id=None)

        result = await _dispatch(provider, "transaction.completed", _txn(row["id"]))

        stored = fake_crud.rows("transactions")[0]
        assert (stored["payment_status"], stored["transaction_id"]) == ("completed", TXN_ID)
        assert _neutral(provider, result) == "payment_completed"

    async def test_foreign_transaction_ignored(self, fake_crud):
        provider = _provider(fake_crud)
        _row(fake_crud, transaction_id=None, payment_service="other")

        result = await _dispatch(provider, "transaction.completed", _txn(1, instance="other"))

        assert result["success"] is True
        assert result["already_processed"] is True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"
        assert _neutral(provider, result) is None

    async def test_custom_data_for_another_instance_is_foreign(self, fake_crud):
        provider = _provider(fake_crud)
        _row(fake_crud, transaction_id=None)

        result = await _dispatch(provider, "transaction.completed", _txn(1, instance="other"))

        assert result["already_processed"] is True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_custom_data_naming_a_row_with_another_paddle_id_is_foreign(self, fake_crud):
        provider = _provider(fake_crud)
        _row(fake_crud, transaction_id="txn_other")

        result = await _dispatch(provider, "transaction.completed", _txn(1))

        assert result["already_processed"] is True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_no_custom_data_is_foreign(self, fake_crud):
        provider = _provider(fake_crud)

        result = await _dispatch(provider, "transaction.completed", _txn(None, txn_id="txn_x"))

        assert result["already_processed"] is True


class TestRenewal:
    def _initial(self, fake_crud):
        return _row(fake_crud, payment_status="completed", subscription_id=SUB_ID)

    async def test_a_renewal_saves_a_new_row_and_reports_subscription_renewed(self, fake_crud):
        provider = _provider(fake_crud)
        initial = self._initial(fake_crud)
        data = _txn(initial["id"], origin="subscription_recurring", txn_id="txn_renew1", subscription_id=SUB_ID)

        result = await _dispatch(provider, "transaction.completed", data)

        rows = fake_crud.rows("transactions")
        assert len(rows) == 2
        renewal = rows[1]
        assert renewal["transaction_type"] == "subscription_renewal"
        assert (renewal["transaction_id"], renewal["subscription_id"]) == ("txn_renew1", SUB_ID)
        assert (renewal["amount"], renewal["net_amount"], renewal["currency"]) == (1155, 1000, "USD")
        assert (renewal["payment_status"], renewal["user_id"], renewal["payment_service"]) == ("completed", "42", "main")
        assert rows[0]["transaction_id"] == TXN_ID
        assert result["transaction_id"] == renewal["id"]
        assert _neutral(provider, result) == "subscription_renewed"

    async def test_renewal_dedup(self, fake_crud):
        provider = _provider(fake_crud)
        initial = self._initial(fake_crud)
        data = _txn(initial["id"], origin="subscription_recurring", txn_id="txn_renew1", subscription_id=SUB_ID)

        await _dispatch(provider, "transaction.completed", data)
        second = await _dispatch(provider, "transaction.completed", data)

        assert len(fake_crud.rows("transactions")) == 2
        assert second["already_processed"] is True
        assert _neutral(provider, second) is None

    async def test_a_renewal_never_completes_the_initial_row(self, fake_crud):
        """Renewals inherit the subscription's custom_data (the initial row's id)."""
        provider = _provider(fake_crud)
        initial = _row(fake_crud, transaction_id=None, subscription_id=SUB_ID)
        data = _txn(initial["id"], origin="subscription_recurring", txn_id="txn_renew1", subscription_id=SUB_ID)

        await _dispatch(provider, "transaction.completed", data)

        rows = fake_crud.rows("transactions")
        assert rows[0]["payment_status"] == "pending"
        assert rows[0]["transaction_id"] is None
        assert rows[1]["transaction_type"] == "subscription_renewal"

    async def test_a_custom_data_row_without_the_subscription_is_ignored(self, fake_crud):
        """A renewal is matched only by the stored subscription id: custom_data naming a
        completed one-time payment of this instance is not enough."""
        provider = _provider(fake_crud)
        one_time = _row(fake_crud, payment_status="completed")
        data = _txn(one_time["id"], origin="subscription_recurring", txn_id="txn_renew1", subscription_id=SUB_ID)

        result = await _dispatch(provider, "transaction.completed", data)

        assert result["success"] is True
        assert result["already_processed"] is True
        assert _neutral(provider, result) is None
        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "completed"
        assert row.get("subscription_id") is None

    async def test_a_renewal_of_another_instance_is_foreign(self, fake_crud):
        provider = _provider(fake_crud)
        _row(fake_crud, payment_status="completed", subscription_id=SUB_ID, payment_service="other")
        data = _txn(1, origin="subscription_recurring", txn_id="txn_renew1", subscription_id=SUB_ID, instance="other")

        result = await _dispatch(provider, "transaction.completed", data)

        assert result["already_processed"] is True
        assert len(fake_crud.rows("transactions")) == 1

    @pytest.mark.parametrize("origin", ["subscription_charge", "subscription_payment_method_change"])
    async def test_other_subscription_origins_never_complete_the_initial_row(self, fake_crud, origin):
        provider = _provider(fake_crud)
        initial = _row(fake_crud, transaction_id=None, subscription_id=SUB_ID)

        result = await _dispatch(provider, "transaction.completed", _txn(initial["id"], origin=origin, txn_id="txn_x"))

        assert result["already_processed"] is True
        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "pending"


class TestFailures:
    async def test_payment_failed_is_not_final(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud)

        result = await _dispatch(provider, "transaction.payment_failed", _txn(row["id"], status="ready"))

        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"
        assert result["success"] is True
        assert _neutral(provider, result) is None

    async def test_canceled_marks_failed_and_reports_payment_failed(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud)

        result = await _dispatch(provider, "transaction.canceled", _txn(row["id"], status="canceled"))

        assert fake_crud.rows("transactions")[0]["payment_status"] == "failed"
        assert result["transaction_id"] == row["id"]
        assert _neutral(provider, result) == "payment_failed"

    async def test_canceled_never_downgrades_a_settled_row(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud, payment_status="completed")

        result = await _dispatch(provider, "transaction.canceled", _txn(row["id"], status="canceled"))

        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"
        assert _neutral(provider, result) is None

    async def test_canceled_foreign_is_ignored(self, fake_crud):
        provider = _provider(fake_crud)

        result = await _dispatch(provider, "transaction.canceled", _txn(None, txn_id="txn_x", status="canceled"))

        assert result["already_processed"] is True


class TestRefund:
    async def test_full_refund_posts_an_adjustment_and_records_nothing(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud, payment_status="completed", amount=1155)
        calls = _gateway(provider, {("POST", "/adjustments"): _adjustment()})

        result = await provider.refund_payment({"payment_id": TXN_ID})

        assert calls[0].json == {
            "action": "refund", "type": "full", "transaction_id": TXN_ID, "reason": "Requested by merchant",
        }
        assert result["data"] == {"refund_id": ADJ_ID, "status": "pending_approval", "transaction_id": row["id"]}
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_partial_refund_uses_the_line_item(self, fake_crud):
        provider = _provider(fake_crud)
        _row(fake_crud, payment_status="completed", amount=1155)
        calls = _gateway(provider, {
            ("GET", f"/transactions/{TXN_ID}"): {"id": TXN_ID, "details": {"line_items": [{"id": ITEM_ID}]}},
            ("POST", "/adjustments"): _adjustment(total="500"),
        })

        await provider.refund_payment({"payment_id": TXN_ID, "amount": 500, "currency": "USD", "reason": "Goodwill"})

        assert calls[1].json == {
            "action": "refund", "type": "partial", "transaction_id": TXN_ID, "reason": "Goodwill",
            "items": [{"item_id": ITEM_ID, "type": "partial", "amount": "500"}],
        }

    async def test_partial_refund_of_several_items_is_refused(self, fake_crud):
        provider = _provider(fake_crud)
        _row(fake_crud, payment_status="completed")
        calls = _gateway(provider, {
            ("GET", f"/transactions/{TXN_ID}"): {"id": TXN_ID, "details": {"line_items": [{"id": "a"}, {"id": "b"}]}},
        })

        with pytest.raises(KirakException) as ei:
            await provider.refund_payment({"payment_id": TXN_ID, "amount": 500})

        assert ei.value.code == "PADDLE_PARTIAL_REFUND_NOT_SUPPORTED"
        assert ei.value.status_code == 400
        assert [c.method for c in calls] == ["GET"]

    async def test_a_refund_while_one_is_pending_surfaces_paddles_error(self, fake_crud):
        provider = _provider(fake_crud)
        _row(fake_crud, payment_status="completed")
        error = _paddle_error(code="adjustment_pending_refund_request")
        _gateway(provider, {("POST", "/adjustments"): error})

        with pytest.raises(KirakException) as ei:
            await provider.refund_payment({"payment_id": TXN_ID})

        assert ei.value is error

    async def test_unknown_transaction_is_not_found(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.refund_payment({"payment_id": TXN_ID})

        assert ei.value.code == "TRANSACTION_NOT_FOUND"
        assert calls == []


class TestAdjustmentEvents:
    async def test_refund_pending_until_adjustment_approved(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud, payment_status="completed", amount=1155)

        created = await _dispatch(provider, "adjustment.created", _adjustment())
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"
        assert _neutral(provider, created) == "refund_pending"
        assert created["refund_id"] == ADJ_ID

        updated = await _dispatch(provider, "adjustment.updated", _adjustment(status="approved"))
        stored = fake_crud.rows("transactions")[0]
        assert stored["payment_status"] == "refunded"
        assert stored["refunded_meta"]["refunds"][0]["id"] == ADJ_ID
        assert stored["refunded_meta"]["refunds"][0]["amount"] == 1155
        assert updated["transaction_id"] == row["id"]
        assert _neutral(provider, updated) == "refund_completed"

    async def test_an_adjustment_created_approved_completes_directly(self, fake_crud):
        provider = _provider(fake_crud)
        _row(fake_crud, payment_status="completed", amount=1155)

        result = await _dispatch(provider, "adjustment.created", _adjustment(status="approved"))

        assert fake_crud.rows("transactions")[0]["payment_status"] == "refunded"
        assert _neutral(provider, result) == "refund_completed"

    async def test_a_repeated_approval_is_already_processed(self, fake_crud):
        provider = _provider(fake_crud)
        _row(fake_crud, payment_status="completed", amount=1155)

        await _dispatch(provider, "adjustment.updated", _adjustment(status="approved"))
        second = await _dispatch(provider, "adjustment.updated", _adjustment(status="approved"))

        assert second["already_processed"] is True
        assert len(fake_crud.rows("transactions")[0]["refunded_meta"]["refunds"]) == 1

    async def test_partial_refunds_add_up(self, fake_crud):
        provider = _provider(fake_crud)
        _row(fake_crud, payment_status="completed", amount=1155)

        await _dispatch(provider, "adjustment.updated", _adjustment(status="approved", total="500", adj_id="adj_1"))
        assert fake_crud.rows("transactions")[0]["payment_status"] == "partially_refunded"
        await _dispatch(provider, "adjustment.updated", _adjustment(status="approved", total="655", adj_id="adj_2"))
        assert fake_crud.rows("transactions")[0]["payment_status"] == "refunded"

    async def test_a_refunded_row_is_never_downgraded(self, fake_crud):
        provider = _provider(fake_crud)
        _row(fake_crud, payment_status="refunded", amount=1155, refunded_meta={"refunds": []})

        await _dispatch(provider, "adjustment.updated", _adjustment(status="approved", total="100", adj_id="adj_late"))

        assert fake_crud.rows("transactions")[0]["payment_status"] == "refunded"

    async def test_an_approval_before_completion_fails_for_redelivery(self, fake_crud):
        provider = _provider(fake_crud)
        _row(fake_crud, payment_status="pending")

        result = await provider._dispatch_event(_event("adjustment.updated", _adjustment(status="approved")))

        assert result["success"] is False
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_rejected_records_no_refund_and_reports_no_event(self, fake_crud):
        provider = _provider(fake_crud)
        _row(fake_crud, payment_status="completed")

        result = await _dispatch(provider, "adjustment.updated", _adjustment(status="rejected"))

        assert result["success"] is True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"
        assert _neutral(provider, result) is None

    async def test_a_foreign_adjustment_is_ignored(self, fake_crud):
        provider = _provider(fake_crud)
        _row(fake_crud, payment_status="completed", payment_service="other")

        result = await _dispatch(provider, "adjustment.updated", _adjustment(status="approved"))

        assert result["already_processed"] is True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_chargeback_event(self, fake_crud):
        provider = _provider(fake_crud)
        row = _row(fake_crud, payment_status="completed")

        result = await _dispatch(provider, "adjustment.created", _adjustment(action="chargeback", status="approved"))

        assert _neutral(provider, result) == "dispute_created"
        assert (result["dispute_id"], result["transaction_id"], result["user_id"]) == (ADJ_ID, row["id"], "42")
        assert (result["amount"], result["currency"]) == (1155, "USD")
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    @pytest.mark.parametrize("data", [
        _adjustment(),
        _adjustment(status="rejected"),
        _adjustment(action="chargeback", status="approved"),
        _adjustment(action="chargeback", status="reversed"),
    ])
    async def test_updates_other_than_a_refund_approval_report_nothing(self, fake_crud, data):
        provider = _provider(fake_crud)
        _row(fake_crud, payment_status="completed")

        first = await _dispatch(provider, "adjustment.updated", dict(data))
        again = await _dispatch(provider, "adjustment.updated", dict(data))

        for result in (first, again):
            assert result["success"] is True
            assert _neutral(provider, result) is None
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    @pytest.mark.parametrize("action", ["credit", "chargeback_warning", "chargeback_reverse"])
    async def test_other_adjustments_report_no_event(self, fake_crud, action):
        provider = _provider(fake_crud)
        _row(fake_crud, payment_status="completed")

        result = await _dispatch(provider, "adjustment.created", _adjustment(action=action, status="approved"))

        assert _neutral(provider, result) is None
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Flutterwave subscriptions (start, binding, cancel, subscription.cancelled) and
read-only disputes. Only the _flutterwave_http seam is mocked.

Fixtures under fixtures/flutterwave/: subscription_cancelled.json is the
subscription.cancelled sample of https://developer.flutterwave.com/docs/webhooks, and
chargeback_*.json the chargeback webhook samples of
https://developer.flutterwave.com/docs/chargebacks (both fetched 2026-09-25),
serialised compactly; verif-hash is this file's SECRET_HASH. Gateway responses follow
ref/get-all-subscriptions (list with meta.page_info), the payment plan object of
docs/payment-plans-1 and the chargeback list sample of docs/chargebacks.
"""
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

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
EMAIL = "user@gmail.com"
PLAN = "3807"
SUB = "4147"
LINK = "https://checkout.flutterwave.com/v3/hosted/pay/flwlnk-01j8hkejppgm"
PLAN_GET = ("GET", f"/payment-plans/{PLAN}")
VERIFY = ("GET", f"/transactions/{TX_ID}/verify")
BY_REFERENCE = ("GET", "/transactions/verify_by_reference")
SUBSCRIPTIONS = ("GET", "/subscriptions")
CHARGEBACKS = ("GET", "/chargebacks")
# The subscription.cancelled fixture's customer and plan.
CANCELLED_EMAIL = "subscriber@example.com"
CANCELLED_PLAN = "10944"
CHARGEBACK_TX_ID = 9752088


def _provider(fake_crud, **overrides):
    config = {"name": "main", "secret_key": SECRET, "secret_hash": SECRET_HASH, **overrides}
    return FlutterwaveProvider(config=config, payments=SimpleNamespace(_kirak=fake_crud, logger=MagicMock()))


def _gateway(provider, routes):
    """A route may be a function of the request's query params; a list is a list response."""
    return fake_http(provider, "_flutterwave_http", routes, answer_arg="params", sequences=False)


def _row(fake_crud, **fields):
    data = {
        "user_id": "42", "payment_status": "pending", "transaction_id": TX_REF, "amount": 500000, "quantity": 1,
        "net_amount": 500000, "currency": "NGN", "payment_service": "main", "payment_email": EMAIL,
        "transaction_type": "subscription", "payment_meta": {"subscription_plan_id": PLAN}, "ipn_dump": {}, **fields,
    }
    fake_crud._ids["transactions"] = fake_crud._ids.get("transactions", 0) + 1
    data["id"] = fake_id(fake_crud._ids["transactions"])
    fake_crud.rows("transactions").append(data)
    return data


def _completed_row(fake_crud, **fields):
    """A first charge completed before its subscription could be bound."""
    return _row(fake_crud, **{"payment_status": "completed", "ipn_dump": {
        "tx_ref": TX_REF, "flutterwave_transaction_id": TX_ID, "flw_ref": "FLW-M03K-02c21a8095c7e064b8b9714db834080b",
    }, **fields})


def _subscription(fake_crud, code=SUB, **fields):
    data = {
        "user_id": "42", "payment_service": "main", "subscription_id": code, "payment_email": EMAIL, "plan_id": PLAN,
        "quantity": 1, "amount": 500000, "net_amount": 500000, "currency": "NGN", "status": "active", **fields,
    }
    fake_crud._ids["subscriptions"] = fake_crud._ids.get("subscriptions", 0) + 1
    data["id"] = fake_id(fake_crud._ids["subscriptions"])
    fake_crud.rows("subscriptions").append(data)
    return data


def _params(**overrides):
    return {
        "user_id": "42", "amount": 500000, "currency": "NGN", "name": "Monthly", "type": "subscription",
        "payment_email": EMAIL, "subscription_plan_id": PLAN, **overrides,
    }


def _plan(amount=5000, currency="NGN"):
    """The payment plan object of docs/payment-plans-1."""
    return {
        "id": int(PLAN), "name": "Church collections plan", "amount": amount, "interval": "monthly", "duration": 48,
        "status": "active", "currency": currency, "plan_token": "rpp_12d2ef3d5ac1c13b9d30",
        "created_at": "2020-01-16T18:08:19.000Z",
    }


def _verified(tx_id=TX_ID, amount=5000, status="successful", **extra):
    return {
        "id": tx_id, "tx_ref": TX_REF, "flw_ref": "FLW-M03K-02c21a8095c7e064b8b9714db834080b", "amount": amount,
        "currency": "NGN", "charged_amount": amount, "app_fee": 70, "merchant_fee": 0, "processor_response": "Approved",
        "auth_model": "noauth", "status": status, "payment_type": "card", "created_at": "2020-03-11T19:22:07.000Z",
        "account_id": 73362, "meta": None, "customer": {"id": 252759, "name": "Kendrick Graham", "email": EMAIL},
        **extra,
    }


def _listed(code=SUB, plan=PLAN, email=EMAIL, status="active"):
    """One item of GET /v3/subscriptions (ref/get-all-subscriptions)."""
    return {
        "id": int(code), "amount": 5000, "customer": {"id": 247546, "customer_email": email}, "plan": int(plan),
        "status": status, "created_at": "2019-12-31T17:00:55.000Z",
    }


def _page(items, current_page=1, total_pages=1):
    return {
        "status": "success", "message": "Plan subscriptions fetched",
        "meta": {"page_info": {"total": len(items), "current_page": current_page, "total_pages": total_pages}},
        "data": items,
    }


def _charge_completed(tx_ref=TX_REF, tx_id=TX_ID, **extra):
    return {"event": "charge.completed", "data": {
        "id": tx_id, "tx_ref": tx_ref, "flw_ref": "PeterEkene/FLW270177170", "amount": 5000, "currency": "NGN",
        "charged_amount": 5000, "status": "successful", "payment_type": "card",
        "created_at": "2020-07-06T19:17:04.000Z", "customer": {"id": 215604089, "email": EMAIL}, **extra,
    }}


def _event_params(body):
    raw = json.dumps(body).encode("utf-8")
    return {"service": "main", "payload": raw, "signature": SECRET_HASH, "headers": {"verif-hash": SECRET_HASH}}


def _fixture_params(payment_fixture, name):
    fixture = payment_fixture("flutterwave", name)
    return {
        "service": "main", "payload": fixture["body"].encode("utf-8"), "signature": fixture["headers"]["verif-hash"],
        "headers": fixture["headers"],
    }


def _fixture_body(payment_fixture, name):
    return json.loads(payment_fixture("flutterwave", name)["body"])


def _event(provider, result):
    return neutral_event(provider.EVENT_MAP.get(result["data"]["event_type"]))


def _unavailable(status=None):
    details = {"status": status, "body": {}} if status else {}
    return GatewayUnavailable("FLUTTERWAVE", "FLUTTERWAVE request failed", details=details)


def _flutterwave_error(status, message):
    return KirakException(
        f"FLUTTERWAVE gateway returned {status}", code="FLUTTERWAVE_ERROR", status_code=400,
        details={"status": status, "body": {"status": "error", "message": message, "data": None}},
    )


def _module(fake_crud, provider):
    return SimpleNamespace(
        _get_provider=lambda name=None: provider, _logger=MagicMock(), _kirak=fake_crud, require_auth=False,
    )


class TestInitiateSubscription:
    async def test_sends_the_plan_at_the_plans_price_and_keeps_it_on_the_row(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {PLAN_GET: _plan(), ("POST", "/payments"): {"link": LINK}})

        result = await provider.initiate_payment(_params(amount=100, quantity=3, payment_meta={"order": "o-1"}))

        assert [(c.method, c.path) for c in calls] == [PLAN_GET, ("POST", "/payments")]
        body = calls[1].json
        assert (body["payment_plan"], body["amount"], body["currency"]) == (3807, "5000.00", "NGN")
        assert body["customer"] == {"email": EMAIL}
        [row] = fake_crud.rows("transactions")
        assert (row["transaction_type"], row["amount"], row["net_amount"], row["quantity"]) == (
            "subscription", 500000, 500000, 1,
        )
        assert row["payment_meta"] == {"order": "o-1", "subscription_plan_id": PLAN}
        assert row["transaction_id"] == body["tx_ref"]
        assert result["data"]["url"] == LINK

    async def test_a_plan_without_an_amount_charges_the_requested_total(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {PLAN_GET: _plan(amount=0), ("POST", "/payments"): {"link": LINK}})

        await provider.initiate_payment(_params(amount=100000, quantity=2))

        assert calls[1].json["amount"] == "2000.00"
        [row] = fake_crud.rows("transactions")
        assert (row["amount"], row["quantity"]) == (200000, 1)

    @pytest.mark.parametrize("plan", ["", None])
    async def test_the_plan_is_required_and_nothing_is_saved(self, fake_crud, plan):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.initiate_payment(_params(subscription_plan_id=plan))

        assert (ei.value.code, ei.value.status_code) == ("MISSING_SUBSCRIPTION_PLAN_ID", 400)
        assert calls == []
        assert fake_crud.rows("transactions") == []

    @pytest.mark.parametrize("plan", ["PLN_x", "../x", "12a"])
    async def test_a_plan_that_is_not_a_flutterwave_id_is_400(self, fake_crud, plan):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.initiate_payment(_params(subscription_plan_id=plan))

        assert (ei.value.code, ei.value.status_code) == ("INVALID_SUBSCRIPTION_PLAN_ID", 400)
        assert calls == []
        assert fake_crud.rows("transactions") == []

    async def test_a_plan_in_another_currency_is_rejected_before_any_save(self, fake_crud):
        """docs/payment-plans-1: the charge currency must be the plan's."""
        provider = _provider(fake_crud)
        calls = _gateway(provider, {PLAN_GET: _plan(currency="USD")})

        with pytest.raises(KirakException) as ei:
            await provider.initiate_payment(_params())

        assert (ei.value.code, ei.value.status_code) == ("PLAN_CURRENCY_MISMATCH", 400)
        assert [(c.method, c.path) for c in calls] == [PLAN_GET]
        assert fake_crud.rows("transactions") == []

    @pytest.mark.parametrize("status", ["cancelled", "cancel", "inactive"])
    async def test_a_plan_that_is_not_active_is_rejected_before_any_save(self, fake_crud, status):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {PLAN_GET: dict(_plan(), status=status)})

        with pytest.raises(KirakException) as ei:
            await provider.initiate_payment(_params())

        assert (ei.value.code, ei.value.status_code) == ("PLAN_NOT_ACTIVE", 400)
        assert [(c.method, c.path) for c in calls] == [PLAN_GET]
        assert fake_crud.rows("transactions") == []

    @pytest.mark.parametrize("plan", [dict(_plan(), status="active"), {k: v for k, v in _plan().items() if k != "status"}])
    async def test_an_active_or_status_less_plan_is_accepted(self, fake_crud, plan):
        provider = _provider(fake_crud)
        _gateway(provider, {PLAN_GET: plan, ("POST", "/payments"): {"link": LINK}})

        await provider.initiate_payment(_params())

        assert len(fake_crud.rows("transactions")) == 1

    async def test_the_plan_currency_is_compared_without_case(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {PLAN_GET: _plan(currency="ngn"), ("POST", "/payments"): {"link": LINK}})

        await provider.initiate_payment(_params(currency="NGN"))

        assert len(fake_crud.rows("transactions")) == 1

    @pytest.mark.parametrize("answer", [_flutterwave_error(404, "Plan not found"), _unavailable(503)])
    async def test_a_plan_read_that_fails_saves_nothing(self, fake_crud, answer):
        provider = _provider(fake_crud)
        _gateway(provider, {PLAN_GET: answer})

        with pytest.raises(KirakException):
            await provider.initiate_payment(_params())

        assert fake_crud.rows("transactions") == []

    @pytest.mark.parametrize("answer", [["x"], {"id": 3807, "amount": 5000}])
    async def test_a_plan_reply_without_currency_is_an_unknown_outcome(self, fake_crud, answer):
        provider = _provider(fake_crud)
        _gateway(provider, {PLAN_GET: answer})

        with pytest.raises(GatewayUnavailable):
            await provider.initiate_payment(_params())

        assert fake_crud.rows("transactions") == []

    @pytest.mark.parametrize("amount", ["five thousand", "NaN", {"value": 5000}])
    async def test_a_plan_amount_that_is_not_a_number_is_an_unknown_outcome(self, fake_crud, amount):
        provider = _provider(fake_crud)
        _gateway(provider, {PLAN_GET: _plan(amount=amount)})

        with pytest.raises(GatewayUnavailable):
            await provider.initiate_payment(_params())

        assert fake_crud.rows("transactions") == []

    async def test_the_operation_layer_lets_a_subscription_through(self, fake_crud):
        from kirak.payments.operations.initiate_payment import _initiate_payment

        provider = _provider(fake_crud)
        calls = _gateway(provider, {PLAN_GET: _plan(), ("POST", "/payments"): {"link": LINK}})

        result = await _initiate_payment(_module(fake_crud, provider), "transactions", _params())

        assert result["data"]["url"] == LINK
        assert calls[1].json["payment_plan"] == 3807


def _lookup(*items, total_pages=1):
    return {VERIFY: _verified(), BY_REFERENCE: _verified(), SUBSCRIPTIONS: _page(list(items), total_pages=total_pages)}


class TestFirstCharge:
    async def test_completes_and_binds_the_subscription_of_the_charge(self, fake_crud):
        row = _row(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, _lookup(_listed()))

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert [(c.method, c.path) for c in calls] == [VERIFY, SUBSCRIPTIONS]
        assert (calls[1].params, calls[1].envelope) == ({"transaction_id": TX_ID, "page": 1}, True)
        data = result["data"]
        assert _event(provider, result) == "payment_completed"
        assert (data["transaction_id"], data["payment_status"], data["amount"], data["subscription_id"]) == (
            row["id"], "completed", 500000, SUB,
        )
        stored = fake_crud.rows("transactions")[0]
        assert (stored["payment_status"], stored["subscription_id"], stored["transaction_id"]) == ("completed", SUB, TX_REF)
        assert stored["ipn_dump"]["flw_ref"] == "FLW-M03K-02c21a8095c7e064b8b9714db834080b"
        [subscription] = fake_crud.rows("subscriptions")
        assert (subscription["subscription_id"], subscription["payment_service"], subscription["status"]) == (SUB, "main", "active")
        assert (subscription["plan_id"], subscription["amount"], subscription["currency"]) == (PLAN, 500000, "NGN")
        assert (subscription["user_id"], subscription["payment_email"]) == ("42", EMAIL)

    async def test_the_first_charge_is_confirmed_by_amount_like_a_payment(self, fake_crud):
        """Verify documents no plan field, so the amount (the plan's price, stored at
        initiate) confirms the charge; the listed subscription's plan confirms the plan."""
        _row(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {VERIFY: _verified(amount=4999)})

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert result["data"]["event_type"] == "charge.completed.unconfirmed"
        assert len(calls) == 1
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_no_subscription_yet_completes_unbound(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, _lookup())

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert _event(provider, result) == "payment_completed"
        assert "subscription_id" not in result["data"]
        assert fake_crud.rows("transactions")[0].get("subscription_id") is None
        assert fake_crud.rows("subscriptions") == []

    async def test_several_subscriptions_for_the_charge_are_never_guessed(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, _lookup(_listed(), _listed("4148")))

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert result["data"]["payment_status"] == "completed"
        assert "subscription_id" not in result["data"]
        assert fake_crud.rows("transactions")[0].get("subscription_id") is None
        assert fake_crud.rows("subscriptions") == []
        assert "ambiguous" in provider.logger.warning.call_args.args[0]

    async def test_a_reply_of_several_pages_is_not_filtered_and_binds_nothing(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, _lookup(_listed(), total_pages=3))

        await provider.handle_webhook(_event_params(_charge_completed()))

        assert fake_crud.rows("transactions")[0].get("subscription_id") is None
        assert fake_crud.rows("subscriptions") == []
        provider.logger.warning.assert_called()

    @pytest.mark.parametrize("item", [_listed(plan="999"), _listed(email="other@example.com"), dict(_listed(), id="x")])
    async def test_a_subscription_not_on_the_plan_or_customer_is_not_bound(self, fake_crud, item):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, _lookup(item))

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert result["data"]["payment_status"] == "completed"
        assert fake_crud.rows("subscriptions") == []

    async def test_a_subscription_that_is_not_active_is_not_bound(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, _lookup(_listed(status="cancelled")))

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert "subscription_id" not in result["data"]
        assert fake_crud.rows("subscriptions") == []

    async def test_a_subscription_saved_for_another_user_is_not_bound_again(self, fake_crud):
        _subscription(fake_crud, user_id="77")
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, _lookup(_listed()))

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert "subscription_id" not in result["data"]
        assert fake_crud.rows("transactions")[0].get("subscription_id") is None

    async def test_the_customer_email_is_matched_without_case(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, _lookup(_listed(email=EMAIL.upper())))

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert result["data"]["subscription_id"] == SUB

    async def test_a_subscription_held_by_another_row_of_this_instance_is_skipped(self, fake_crud):
        _completed_row(fake_crud, transaction_id="kirak-older", subscription_id=SUB)
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, _lookup(_listed()))

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert "subscription_id" not in result["data"]
        assert fake_crud.rows("transactions")[1].get("subscription_id") is None

    async def test_a_row_of_another_instance_does_not_block_the_binding(self, fake_crud):
        _completed_row(fake_crud, transaction_id="kirak-older", subscription_id=SUB, payment_service="other")
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, _lookup(_listed()))

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert result["data"]["subscription_id"] == SUB

    @pytest.mark.parametrize("error", [_unavailable(), _unavailable(429), _unavailable(503)])
    async def test_an_unknown_lookup_outcome_fails_before_any_write(self, fake_crud, error):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {VERIFY: _verified(), SUBSCRIPTIONS: error})

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_event_params(_charge_completed()))

        assert ei.value.status_code == 500
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"
        assert fake_crud.rows("subscriptions") == []

    async def test_a_subscription_row_saved_before_the_claim_is_reused_by_the_redelivery(self, fake_crud):
        _row(fake_crud)
        _subscription(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, _lookup(_listed()))

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert result["data"]["subscription_id"] == SUB
        assert len(fake_crud.rows("subscriptions")) == 1

    async def test_a_lost_claim_still_binds_the_row_it_found(self, fake_crud):
        """Another delivery of the same attempt completed the row, unbound, between the
        lookup and this delivery's claim."""
        _row(fake_crud)
        provider = _provider(fake_crud)

        def lookup(params):
            fake_crud.rows("transactions")[0].update(
                payment_status="completed", ipn_dump={"flutterwave_transaction_id": TX_ID},
            )
            return _page([_listed()])

        _gateway(provider, {VERIFY: _verified(), SUBSCRIPTIONS: lookup})

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert result["data"]["already_processed"] is True
        assert result["data"]["subscription_id"] == SUB
        assert fake_crud.rows("transactions")[0]["subscription_id"] == SUB

    async def test_a_lost_claim_never_overwrites_another_binding(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)

        def lookup(params):
            fake_crud.rows("transactions")[0].update(
                payment_status="completed", subscription_id="4100", ipn_dump={"flutterwave_transaction_id": TX_ID},
            )
            return _page([_listed()])

        _gateway(provider, {VERIFY: _verified(), SUBSCRIPTIONS: lookup})

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert fake_crud.rows("transactions")[0]["subscription_id"] == "4100"
        assert "subscription_id" not in result["data"]

    async def test_a_lost_claim_to_another_attempt_binds_nothing(self, fake_crud):
        """The re-read row was completed by attempt 5555 (a double payment): this
        attempt's subscription is not bound to it."""
        _row(fake_crud)
        provider = _provider(fake_crud)

        def lookup(params):
            fake_crud.rows("transactions")[0].update(
                payment_status="completed", ipn_dump={"flutterwave_transaction_id": 5555},
            )
            return _page([_listed()])

        _gateway(provider, {VERIFY: _verified(), SUBSCRIPTIONS: lookup})

        await provider.handle_webhook(_event_params(_charge_completed()))

        assert fake_crud.rows("transactions")[0].get("subscription_id") is None


class TestLateBinding:
    """No other Flutterwave event can bind later (subscription.cancelled has no id, and
    there is no create event), so verify_payment retries the binding of a completed
    row; a charge.completed that reaches the handler for it does too."""

    async def test_a_charge_completed_reaching_a_completed_unbound_row_binds_it(self, fake_crud):
        """A body not handled before for a completed row: in practice another successful
        attempt of the same checkout, since an identical repeat is deduplicated before
        the handler and Flutterwave does not redeliver after a 200."""
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, _lookup(_listed()))

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert [(c.method, c.path) for c in calls] == [SUBSCRIPTIONS]
        assert (result["data"]["already_processed"], result["data"]["subscription_id"]) == (True, SUB)
        assert fake_crud.rows("transactions")[0]["subscription_id"] == SUB
        assert fake_crud.rows("subscriptions")[0]["subscription_id"] == SUB

    async def test_a_repeated_charge_completed_with_nothing_listed_still_acknowledges(self, fake_crud):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, _lookup())

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert result["data"]["already_processed"] is True
        assert "subscription_id" not in result["data"]

    async def test_a_lost_binding_race_reports_the_rows_subscription(self, fake_crud):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)

        def lookup(params):
            fake_crud.rows("transactions")[0]["subscription_id"] = "4100"
            return _page([_listed()])

        _gateway(provider, {BY_REFERENCE: _verified(), SUBSCRIPTIONS: lookup})

        result = await provider.verify_payment({"payment_id": TX_REF})

        assert result["data"]["subscription_id"] == "4100"
        assert fake_crud.rows("transactions")[0]["subscription_id"] == "4100"

    @pytest.mark.parametrize("error", [_unavailable(), _unavailable(503)])
    async def test_an_unknown_lookup_outcome_is_logged_and_verify_still_answers(self, fake_crud, error):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {BY_REFERENCE: _verified(), SUBSCRIPTIONS: error})

        result = await provider.verify_payment({"payment_id": TX_REF})

        assert result["data"]["status"] == "completed"
        assert "subscription_id" not in result["data"]
        provider.logger.warning.assert_called()

    async def test_a_concurrent_save_of_the_subscription_is_reused(self, fake_crud):
        """Another request saved the same subscription between the check and the create:
        the unique subscription_id rejects this create, and the saved row is used."""
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, _lookup(_listed()))
        create = fake_crud.create

        async def racing_create(model, data, **options):
            payload = {"data": data, **options}
            if model == "subscriptions":
                await create(model, data, **options)
                raise RuntimeError("duplicate key value violates unique constraint")
            return await create(model, data, **options)

        fake_crud.create = racing_create

        result = await provider.verify_payment({"payment_id": TX_REF})

        assert result["data"]["subscription_id"] == SUB
        assert len(fake_crud.rows("subscriptions")) == 1

    async def test_a_failed_save_with_no_row_saved_still_raises(self, fake_crud):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, _lookup(_listed()))

        async def failing_create(model, data, **options):
            payload = {"data": data, **options}
            raise RuntimeError("database down")

        fake_crud.create = failing_create

        with pytest.raises(RuntimeError):
            await provider.verify_payment({"payment_id": TX_REF})

    async def test_verify_payment_binds_a_completed_unbound_row(self, fake_crud):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, _lookup(_listed()))

        result = await provider.verify_payment({"payment_id": TX_REF})

        assert (calls[-1].path, calls[-1].params) == ("/subscriptions", {"transaction_id": TX_ID, "page": 1})
        assert (result["data"]["status"], result["data"]["subscription_id"]) == ("completed", SUB)
        assert fake_crud.rows("transactions")[0]["subscription_id"] == SUB
        assert fake_crud.rows("subscriptions")[0]["subscription_id"] == SUB

    async def test_still_nothing_to_bind_leaves_it_unbound(self, fake_crud):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, _lookup())

        result = await provider.verify_payment({"payment_id": TX_REF})

        assert "subscription_id" not in result["data"]
        assert fake_crud.rows("transactions")[0].get("subscription_id") is None

    async def test_a_bound_row_is_reported_without_a_lookup(self, fake_crud):
        _completed_row(fake_crud, subscription_id=SUB)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {BY_REFERENCE: _verified()})

        result = await provider.verify_payment({"payment_id": TX_REF})

        assert result["data"]["subscription_id"] == SUB
        assert [(c.method, c.path) for c in calls] == [BY_REFERENCE]

    async def test_a_pending_row_is_not_bound_by_verify_payment(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {BY_REFERENCE: _verified()})

        result = await provider.verify_payment({"payment_id": TX_REF})

        assert result["data"]["status"] == "processing"
        assert all(c.path != "/subscriptions" for c in calls)

    async def test_a_one_time_row_is_never_looked_up(self, fake_crud):
        _completed_row(fake_crud, transaction_type="one_time", payment_meta={})
        provider = _provider(fake_crud)
        calls = _gateway(provider, {BY_REFERENCE: _verified()})

        await provider.verify_payment({"payment_id": TX_REF})

        assert all(c.path != "/subscriptions" for c in calls)


class TestRenewalCharges:
    """Flutterwave renewals are not recorded: nothing links a renewal charge.completed
    to a subscription."""

    async def test_a_foreign_charge_on_a_payment_plan_is_only_logged(self, fake_crud):
        _completed_row(fake_crud, subscription_id=SUB)
        _subscription(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})
        fetch = fake_crud.fetch
        models = []

        async def tracking_fetch(model, where=None, **options):
            params = {**(where or {}), **options}
            models.append(model)
            return await fetch(model, where, **options)

        fake_crud.fetch = tracking_fetch

        result = await provider.handle_webhook(_event_params(_charge_completed(
            tx_ref="Links-616626414629", tx_id=285959875, payment_plan=int(PLAN),
        )))

        assert result["data"]["already_processed"] is True
        assert calls == []
        assert "subscriptions" not in models
        assert len(fake_crud.rows("transactions")) == 1
        assert "not recorded" in provider.logger.info.call_args.args[0]
        provider.logger.warning.assert_not_called()

    async def test_a_foreign_charge_without_a_plan_is_not_logged_as_a_renewal(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {})

        await provider.handle_webhook(_event_params(_charge_completed(tx_ref="Links-1")))

        assert not any("not recorded" in str(c.args) for c in provider.logger.info.call_args_list)


class TestCancel:
    async def test_cancels_now_through_the_api(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("PUT", f"/subscriptions/{SUB}/cancel"): _listed(status="cancelled")})

        result = await provider.cancel_subscription({"subscription_id": SUB})

        assert [(c.method, c.path) for c in calls] == [("PUT", f"/subscriptions/{SUB}/cancel")]
        assert result["data"] == {"subscription_id": SUB, "status": "canceled"}

    async def test_a_confirmed_cancel_marks_this_instances_row_cancelled(self, fake_crud, payment_fixture):
        _subscription(fake_crud)
        _subscription(fake_crud, "4999", payment_service="other")
        provider = _provider(fake_crud)
        _gateway(provider, {("PUT", f"/subscriptions/{SUB}/cancel"): _listed(status="cancelled")})

        await provider.cancel_subscription({"subscription_id": SUB})

        assert [s["status"] for s in fake_crud.rows("subscriptions")] == ["canceled", "active"]

    async def test_the_later_webhook_then_reports_nothing(self, fake_crud):
        _subscription(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("PUT", f"/subscriptions/{SUB}/cancel"): _listed(status="cancelled")})
        await provider.cancel_subscription({"subscription_id": SUB})

        result = await provider.handle_webhook(_event_params({"event": "subscription.cancelled", "data": {
            "status": "deactivated", "customer": {"email": EMAIL}, "plan": {"id": int(PLAN)},
        }}))

        assert result["data"]["already_processed"] is True
        assert len(calls) == 1

    @pytest.mark.parametrize("answer", [_listed(status="active"), {"id": int(SUB)}, ["x"]])
    async def test_an_unconfirmed_cancel_writes_nothing(self, fake_crud, answer):
        _subscription(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("PUT", f"/subscriptions/{SUB}/cancel"): answer})

        result = await provider.cancel_subscription({"subscription_id": SUB})

        assert result["data"]["status"] == "canceled"
        assert fake_crud.rows("subscriptions")[0]["status"] == "active"

    async def test_an_ended_row_is_not_rewritten(self, fake_crud):
        _subscription(fake_crud, status="canceled")
        provider = _provider(fake_crud)
        _gateway(provider, {("PUT", f"/subscriptions/{SUB}/cancel"): _listed(status="cancelled")})
        update = fake_crud.update
        writes = []

        async def tracking_update(model, where=None, data=None, **options):
            payload = {"where": where or {}, "data": data, **options}
            result = await update(model, where, data, **options)
            writes.append((model, result["data"]["updated_count"]))
            return result

        fake_crud.update = tracking_update

        await provider.cancel_subscription({"subscription_id": SUB})

        assert writes == [("subscriptions", 0)]

    async def test_at_period_end_is_not_supported(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.cancel_subscription({"subscription_id": SUB, "at_period_end": True})

        assert (ei.value.code, ei.value.status_code) == ("NOT_SUPPORTED", 501)
        assert calls == []

    @pytest.mark.parametrize("sub_id", ["SUB_x", "1/../2"])
    async def test_an_id_that_is_not_numeric_is_400_without_a_call(self, fake_crud, sub_id):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.cancel_subscription({"subscription_id": sub_id})

        assert (ei.value.code, ei.value.status_code) == ("INVALID_SUBSCRIPTION_ID", 400)
        assert calls == []

    async def test_a_refused_cancel_propagates(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {("PUT", f"/subscriptions/{SUB}/cancel"): _flutterwave_error(400, "No subscription found")})

        with pytest.raises(KirakException) as ei:
            await provider.cancel_subscription({"subscription_id": SUB})

        assert ei.value.code == "FLUTTERWAVE_ERROR"

    async def test_update_and_pause_are_not_supported(self, fake_crud):
        from kirak.payments.operations.capabilities import _pause_subscription, _update_subscription

        provider = _provider(fake_crud)
        payments = _module(fake_crud, provider)

        for operation, params in ((_update_subscription, {"new_plan_id": "1"}), (_pause_subscription, {})):
            with pytest.raises(KirakException) as ei:
                await operation(payments, "payments", {"subscription_id": SUB, **params},
                                {"role": "system", "user_id": None, "token": None})
            assert (ei.value.code, ei.value.status_code) == ("NOT_SUPPORTED", 501)

    async def test_the_billing_portal_is_not_supported(self, fake_crud):
        from kirak.payments.operations.billing_portal import _get_billing_portal

        provider = _provider(fake_crud)

        with pytest.raises(KirakException) as ei:
            await _get_billing_portal(_module(fake_crud, provider), "payments", {"user_id": "42"},
                                      {"role": "system", "user_id": None, "token": None})

        assert (ei.value.code, ei.value.status_code) == ("NOT_SUPPORTED", 501)


def _cancelled_subscription(fake_crud, code="4147", **fields):
    return _subscription(fake_crud, code, **{"payment_email": CANCELLED_EMAIL, "plan_id": CANCELLED_PLAN, **fields})


class TestSubscriptionCancelled:
    async def test_the_documented_event_cancels_the_listed_row(self, fake_crud, payment_fixture):
        _cancelled_subscription(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {SUBSCRIPTIONS: _page([_listed("4147", CANCELLED_PLAN, CANCELLED_EMAIL, "cancelled")])})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_cancelled"))

        [call] = calls
        assert call.params == {"email": CANCELLED_EMAIL, "plan": 10944, "status": "cancelled", "page": 1}
        data = result["data"]
        assert _event(provider, result) == "subscription_cancelled"
        assert (data["subscription_id"], data["subscription_status"], data["user_id"]) == ("4147", "canceled", "42")
        assert fake_crud.rows("subscriptions")[0]["status"] == "canceled"

    async def test_only_rows_of_this_instance_listed_as_cancelled_are_written(self, fake_crud, payment_fixture):
        _cancelled_subscription(fake_crud, "4147")
        _cancelled_subscription(fake_crud, "4148")
        _cancelled_subscription(fake_crud, "4149", payment_service="other")
        provider = _provider(fake_crud)
        _gateway(provider, {SUBSCRIPTIONS: _page([
            _listed("4147", CANCELLED_PLAN, CANCELLED_EMAIL, "cancelled"),
            _listed("4149", CANCELLED_PLAN, CANCELLED_EMAIL, "cancelled"),
            _listed("4148", CANCELLED_PLAN, CANCELLED_EMAIL, "active"),
        ])})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_cancelled"))

        assert result["data"]["subscription_ids"] == ["4147"]
        assert [s["status"] for s in fake_crud.rows("subscriptions")] == ["canceled", "active", "active"]

    async def test_the_email_is_matched_without_case(self, fake_crud, payment_fixture):
        _cancelled_subscription(fake_crud, payment_email=CANCELLED_EMAIL.upper())
        provider = _provider(fake_crud)
        _gateway(provider, {SUBSCRIPTIONS: _page([_listed("4147", CANCELLED_PLAN, CANCELLED_EMAIL, "cancelled")])})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_cancelled"))

        assert _event(provider, result) == "subscription_cancelled"

    async def test_a_cancelled_subscription_is_never_changed_again(self, fake_crud, payment_fixture):
        _cancelled_subscription(fake_crud, status="canceled")
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_cancelled"))

        assert result["data"]["already_processed"] is True
        assert calls == []

    async def test_a_row_cancelled_between_read_and_write_reports_nothing(self, fake_crud, payment_fixture):
        _cancelled_subscription(fake_crud)
        provider = _provider(fake_crud)

        def listing(params):
            fake_crud.rows("subscriptions")[0]["status"] = "canceled"
            return _page([_listed("4147", CANCELLED_PLAN, CANCELLED_EMAIL, "cancelled")])

        _gateway(provider, {SUBSCRIPTIONS: listing})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_cancelled"))

        assert result["data"]["already_processed"] is True
        assert "subscription_id" not in result["data"]

    @pytest.mark.parametrize("fields", [
        {"payment_service": "other"}, {"plan_id": "999"}, {"payment_email": "other@example.com"},
    ])
    async def test_no_row_of_this_instance_is_foreign_without_a_call(self, fake_crud, payment_fixture, fields):
        _cancelled_subscription(fake_crud, **fields)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_cancelled"))

        assert result["data"]["already_processed"] is True
        assert calls == []
        assert fake_crud.rows("subscriptions")[0]["status"] == "active"

    @pytest.mark.parametrize("data", [{}, {"customer": {"email": CANCELLED_EMAIL}}, {"plan": {"id": 10944}}])
    async def test_an_event_without_email_or_plan_is_foreign(self, fake_crud, data):
        _cancelled_subscription(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        result = await provider.handle_webhook(_event_params({"event": "subscription.cancelled", "data": data}))

        assert result["data"]["already_processed"] is True
        assert calls == []

    async def test_a_row_not_listed_as_cancelled_is_not_written(self, fake_crud, payment_fixture):
        """The body is never trusted alone: Flutterwave must list the subscription. Other
        cancelled subscriptions of the customer on the plan are listed, so the list is
        current and the event is acknowledged."""
        _cancelled_subscription(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {SUBSCRIPTIONS: _page([_listed("5001", CANCELLED_PLAN, CANCELLED_EMAIL, "cancelled")])})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_cancelled"))

        assert result["data"]["already_processed"] is True
        assert fake_crud.rows("subscriptions")[0]["status"] == "active"

    async def test_an_empty_cancelled_list_fails_so_the_redelivery_checks_again(self, fake_crud, payment_fixture):
        """Flutterwave announced a cancellation it does not list yet: nothing is written
        and the webhook fails (500), so the redelivery re-reads the list."""
        _cancelled_subscription(fake_crud)
        provider = _provider(fake_crud)
        listings = [_page([]), _page([_listed("4147", CANCELLED_PLAN, CANCELLED_EMAIL, "cancelled")])]
        _gateway(provider, {SUBSCRIPTIONS: lambda params: listings.pop(0)})

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_cancelled"))

        assert ei.value.status_code == 500
        assert fake_crud.rows("subscriptions")[0]["status"] == "active"
        result = await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_cancelled"))
        assert _event(provider, result) == "subscription_cancelled"
        assert fake_crud.rows("subscriptions")[0]["status"] == "canceled"

    async def test_an_identical_second_cancellation_is_not_dropped_as_a_duplicate(self, fake_crud, payment_fixture):
        """The body has no id or time: a resubscribe then cancel on the same plan sends
        the same bytes again, so this event is not deduplicated on its body hash."""
        _cancelled_subscription(fake_crud, "4147")
        _cancelled_subscription(fake_crud, "4148")
        provider = _provider(fake_crud)
        listings = [
            _page([_listed("4147", CANCELLED_PLAN, CANCELLED_EMAIL, "cancelled")]),
            _page([_listed(code, CANCELLED_PLAN, CANCELLED_EMAIL, "cancelled") for code in ("4147", "4148")]),
        ]
        _gateway(provider, {SUBSCRIPTIONS: lambda params: listings.pop(0)})

        first = await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_cancelled"))
        second = await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_cancelled"))

        assert (first["data"]["subscription_ids"], second["data"]["subscription_ids"]) == (["4147"], ["4148"])
        assert "already_processed" not in second["data"]
        assert [s["status"] for s in fake_crud.rows("subscriptions")] == ["canceled", "canceled"]
        assert fake_crud.rows("webhook_events") == []

    async def test_a_redelivery_reports_nothing_twice(self, fake_crud, payment_fixture):
        _cancelled_subscription(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {SUBSCRIPTIONS: _page([_listed("4147", CANCELLED_PLAN, CANCELLED_EMAIL, "cancelled")])})

        await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_cancelled"))
        again = await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_cancelled"))

        assert again["data"]["already_processed"] is True
        assert "subscription_id" not in again["data"]
        assert len(calls) == 1

    async def test_other_events_are_still_deduplicated(self, fake_crud, payment_fixture):
        provider = _provider(fake_crud)
        # A chargeback of another database's charge: acknowledged, so marked processed.
        _gateway(provider, {CHARGEBACKS: [_chargeback("0550726510071683619721660", 22221, tx_ref="Links-1")]})

        await provider.handle_webhook(_fixture_params(payment_fixture, "chargeback_initiated"))
        again = await provider.handle_webhook(_fixture_params(payment_fixture, "chargeback_initiated"))

        assert again["data"]["message"] == "Duplicate event, already processed"

    async def test_the_listing_stops_at_the_page_cap(self, fake_crud, payment_fixture):
        _cancelled_subscription(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {SUBSCRIPTIONS: lambda params: _page(
            [_listed(str(6000 + params["page"]), CANCELLED_PLAN, CANCELLED_EMAIL, "cancelled")], params["page"], 1000,
        )})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_cancelled"))

        assert len(calls) == 50
        assert result["data"]["already_processed"] is True
        assert fake_crud.rows("subscriptions")[0]["status"] == "active"
        provider.logger.warning.assert_called()

    @pytest.mark.parametrize("meta", [["x"], {"page_info": "x"}, {"page_info": ["x"]}])
    async def test_paging_meta_that_is_not_an_object_is_an_unknown_outcome(self, fake_crud, payment_fixture, meta):
        _cancelled_subscription(fake_crud)
        provider = _provider(fake_crud)
        page = dict(_page([_listed("4147", CANCELLED_PLAN, CANCELLED_EMAIL, "cancelled")]), meta=meta)
        _gateway(provider, {SUBSCRIPTIONS: page})

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_cancelled"))

        assert ei.value.status_code == 500
        assert fake_crud.rows("subscriptions")[0]["status"] == "active"

    async def test_the_list_is_paged_until_the_rows_are_found(self, fake_crud, payment_fixture):
        _cancelled_subscription(fake_crud)
        provider = _provider(fake_crud)
        pages = {
            1: _page([_listed("5001", CANCELLED_PLAN, CANCELLED_EMAIL, "cancelled")], 1, 3),
            2: _page([_listed("4147", CANCELLED_PLAN, CANCELLED_EMAIL, "cancelled")], 2, 3),
        }
        calls = _gateway(provider, {SUBSCRIPTIONS: lambda params: pages[params["page"]]})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_cancelled"))

        assert [c.params["page"] for c in calls] == [1, 2]
        assert result["data"]["subscription_id"] == "4147"

    async def test_the_last_page_ends_the_listing(self, fake_crud, payment_fixture):
        _cancelled_subscription(fake_crud)
        provider = _provider(fake_crud)
        pages = {n: _page([_listed(str(5000 + n), CANCELLED_PLAN, CANCELLED_EMAIL, "cancelled")], n, 2) for n in (1, 2)}
        calls = _gateway(provider, {SUBSCRIPTIONS: lambda params: pages[params["page"]]})

        await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_cancelled"))

        assert [c.params["page"] for c in calls] == [1, 2]
        assert fake_crud.rows("subscriptions")[0]["status"] == "active"

    @pytest.mark.parametrize("error", [_unavailable(), _unavailable(429), ["not", "an", "envelope"]])
    async def test_an_unknown_outcome_raises_and_writes_nothing(self, fake_crud, payment_fixture, error):
        _cancelled_subscription(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {SUBSCRIPTIONS: error})

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_cancelled"))

        assert ei.value.status_code == 500
        assert fake_crud.rows("subscriptions")[0]["status"] == "active"
        assert fake_crud.rows("webhook_events") == []


def _chargeback(flw_ref, chargeback_id, tx_ref=TX_REF, transaction_id=CHARGEBACK_TX_ID, status="initiated", amount=500):
    """One item of GET /v3/chargebacks (docs/chargebacks list sample)."""
    return {
        "id": chargeback_id, "amount": amount, "flw_ref": flw_ref, "status": status, "stage": "new",
        "comment": "Fraud dispute", "meta": {"uploaded_proof": None, "history": []},
        "due_date": "2025-11-14T15:23:58.000Z", "settlement_id": "NEW", "created_at": "2025-10-29T15:23:58.000Z",
        "transaction_id": transaction_id, "tx_ref": tx_ref,
    }


def _disputed_row(fake_crud, flw_ref, **fields):
    return _row(fake_crud, **{
        "payment_status": "completed", "transaction_type": "one_time", "payment_meta": {},
        "ipn_dump": {"tx_ref": TX_REF, "flutterwave_transaction_id": CHARGEBACK_TX_ID, "flw_ref": flw_ref}, **fields,
    })


class TestDisputes:
    async def test_get_dispute_reads_the_chargeback_by_id(self, fake_crud):
        provider = _provider(fake_crud)
        item = _chargeback("FLW-MOCK-05239b31a7f5c268bd4fba4cb74803a5", 1603, status="accepted")
        calls = _gateway(provider, {CHARGEBACKS: [item]})

        result = await provider.get_dispute({"dispute_id": "1603"})

        assert [(c.method, c.path, c.params) for c in calls] == [("GET", "/chargebacks", {"id": "1603"})]
        assert result["data"] == {"dispute_id": 1603, "status": "accepted", "dispute": item}

    async def test_a_listed_chargeback_with_another_id_is_not_it(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGEBACKS: [_chargeback("FLW-x", 1599)]})

        with pytest.raises(KirakException) as ei:
            await provider.get_dispute({"dispute_id": 1603})

        assert (ei.value.code, ei.value.status_code) == ("DISPUTE_NOT_FOUND", 404)

    async def test_a_dispute_id_that_is_not_numeric_is_400(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.get_dispute({"dispute_id": "FLW-MOCK-x"})

        assert (ei.value.code, ei.value.status_code) == ("INVALID_DISPUTE_ID", 400)
        assert calls == []

    async def test_a_list_reply_that_is_not_a_list_is_an_unknown_outcome(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGEBACKS: {"id": 1603}})

        with pytest.raises(GatewayUnavailable):
            await provider.get_dispute({"dispute_id": 1603})

    async def test_evidence_submission_is_not_supported(self, fake_crud):
        from kirak.payments.operations.capabilities import _submit_dispute_evidence

        provider = _provider(fake_crud)

        with pytest.raises(KirakException) as ei:
            await _submit_dispute_evidence(
                _module(fake_crud, provider), "payments", {"dispute_id": "1603", "evidence": {}},
                {"role": "system", "user_id": None, "token": None},
            )

        assert (ei.value.code, ei.value.status_code) == ("NOT_SUPPORTED", 501)

    async def test_the_documented_chargeback_initiated_is_reported_without_a_write(self, fake_crud, payment_fixture):
        flw_ref = "0550726510071683619721660"
        row = _disputed_row(fake_crud, flw_ref)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {CHARGEBACKS: [_chargeback(flw_ref, 22221)]})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "chargeback_initiated"))

        assert [(c.path, c.params) for c in calls] == [("/chargebacks", {"flw_ref": flw_ref})]
        data = result["data"]
        assert _event(provider, result) == "dispute_created"
        assert (data["dispute_id"], data["dispute_status"], data["transaction_id"], data["user_id"]) == (
            22221, "initiated", row["id"], "42",
        )
        assert (data["amount"], data["currency"], data["gateway_amount"]) == (50000, "NGN", 500)
        stored = fake_crud.rows("transactions")[0]
        assert stored["payment_status"] == "completed"
        assert stored["ipn_dump"] == {"tx_ref": TX_REF, "flutterwave_transaction_id": CHARGEBACK_TX_ID, "flw_ref": flw_ref}

    @pytest.mark.parametrize("name, status", [
        ("chargeback_accepted", "accepted"), ("chargeback_declined", "declined"), ("chargeback_lost", "lost"),
    ])
    async def test_later_chargeback_events_are_updates_with_the_api_status(self, fake_crud, payment_fixture, name, status):
        data = _fixture_body(payment_fixture, name)["data"]
        _disputed_row(fake_crud, data["flw_ref"])
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGEBACKS: [_chargeback(data["flw_ref"], data["id"], status=status)]})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, name))

        assert _event(provider, result) == "dispute_updated"
        assert result["data"]["dispute_status"] == status

    @pytest.mark.parametrize("event", ["chargeback.won", "chargeback.reversed"])
    async def test_undocumented_won_and_reversed_events_are_updates(self, fake_crud, payment_fixture, event):
        """Statuses of docs/chargebacks whose events are not documented: mapped like the
        documented updates in case Flutterwave sends them."""
        body = _fixture_body(payment_fixture, "chargeback_lost")
        _disputed_row(fake_crud, body["data"]["flw_ref"])
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGEBACKS: [_chargeback(body["data"]["flw_ref"], body["data"]["id"], status="won")]})

        result = await provider.handle_webhook(_event_params(dict(body, event=event)))

        assert _event(provider, result) == "dispute_updated"
        assert result["data"]["dispute_status"] == "won"

    async def test_the_row_is_matched_by_its_stored_transaction_id(self, fake_crud, payment_fixture):
        """A chargeback on another attempt of the same tx_ref (a double payment) is not
        the charge that completed the row."""
        flw_ref = "0550726510071683619721660"
        _disputed_row(fake_crud, "FLW-other", ipn_dump={"flutterwave_transaction_id": 1, "flw_ref": "FLW-other"})
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGEBACKS: [_chargeback(flw_ref, 22221)]})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "chargeback_initiated"))

        assert result["data"]["already_processed"] is True
        provider.logger.warning.assert_called()

    @pytest.mark.parametrize("listed", [
        [_chargeback("0550726510071683619721660", 22221, tx_ref="Links-1")],
        [_chargeback("0550726510071683619721660", 22221), _chargeback("0550726510071683619721660", 22221)],
    ])
    async def test_a_chargeback_this_instance_cannot_match_is_foreign(self, fake_crud, payment_fixture, listed):
        _disputed_row(fake_crud, "0550726510071683619721660")
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGEBACKS: listed})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "chargeback_initiated"))

        assert result["data"]["already_processed"] is True

    @pytest.mark.parametrize("listed", [
        [], [_chargeback("0550726510071683619721660", 99)], [_chargeback("other", 22221)],
    ])
    async def test_a_chargeback_not_listed_yet_fails_so_it_is_redelivered(self, fake_crud, payment_fixture, listed):
        """The list lags behind the event, as the subscriptions list does for
        subscription.cancelled: failing lets the redelivery look again."""
        _disputed_row(fake_crud, "0550726510071683619721660")
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGEBACKS: listed})

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_fixture_params(payment_fixture, "chargeback_initiated"))

        assert ei.value.status_code == 500
        assert fake_crud.rows("webhook_events") == []

    async def test_a_chargeback_on_a_subscription_first_charge_is_reported(self, fake_crud, payment_fixture):
        flw_ref = "0550726510071683619721660"
        row = _disputed_row(fake_crud, flw_ref, transaction_type="subscription", subscription_id=SUB)
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGEBACKS: [_chargeback(flw_ref, 22221)]})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "chargeback_initiated"))

        assert _event(provider, result) == "dispute_created"
        assert result["data"]["transaction_id"] == row["id"]

    async def test_a_chargeback_on_another_instance_is_foreign(self, fake_crud, payment_fixture):
        flw_ref = "0550726510071683619721660"
        _disputed_row(fake_crud, flw_ref, payment_service="other")
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGEBACKS: [_chargeback(flw_ref, 22221)]})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "chargeback_initiated"))

        assert result["data"]["already_processed"] is True

    async def test_an_unknown_lookup_outcome_fails(self, fake_crud, payment_fixture):
        _disputed_row(fake_crud, "0550726510071683619721660")
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGEBACKS: _unavailable(503)})

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_fixture_params(payment_fixture, "chargeback_initiated"))

        assert ei.value.status_code == 500

    async def test_a_chargeback_without_flw_ref_is_foreign_without_a_call(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        result = await provider.handle_webhook(_event_params({"event": "chargeback.initiated", "data": {"id": 1}}))

        assert result["data"]["already_processed"] is True
        assert calls == []


class TestCapabilities:
    def test_capabilities(self, fake_crud):
        assert FlutterwaveProvider.SUPPORTS_SUBSCRIPTIONS is True
        assert sorted(_provider(fake_crud).capabilities) == [
            "dispute_read", "off_session", "payment_methods", "subscription_cancel", "subscriptions",
        ]

    def test_providers_route(self, fake_crud, open_payments):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from kirak.payments.router import get_router

        provider = _provider(fake_crud)
        module = open_payments()
        module._providers = SimpleNamespace(names=["main"])
        module._get_provider = lambda name=None: provider
        app = FastAPI()
        app.include_router(get_router(module), prefix="/payments")

        response = TestClient(app).get("/payments/providers")

        assert response.json()["data"]["providers"] == [{
            "name": "main", "type": "flutterwave",
            "capabilities": ["dispute_read", "off_session", "payment_methods", "subscription_cancel", "subscriptions"],
        }]

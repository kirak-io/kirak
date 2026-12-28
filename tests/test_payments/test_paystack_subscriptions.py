# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Paystack subscriptions, lifecycle, manage link and disputes. Only the _paystack_http
seam is mocked.

The subscription, invoice and dispute fixtures under fixtures/paystack/
are the docs' webhook samples (https://paystack.com/docs/payments/webhooks/, the JSON
the page renders from github.com/PaystackOSS/doc-code-snippets
src/doc/payments/webhooks/events/*.json, fetched 2026-09-25), serialised compactly and
signed with this file's SECRET, since the docs show no signature. Gateway responses
follow the samples in src/api/subscriptions/{list,fetch,disable,manage-link} and
src/api/disputes/fetch of the same repository.
"""
import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kirak.core.exceptions import KirakException
from kirak.payments.operations.webhook import neutral_event
from kirak.payments.services.paystack import PaystackProvider
from kirak.core.http import GatewayUnavailable
from tests.test_payments.conftest import fake_http, fake_id

SECRET = "sk_test_kirakfixturesecret"
REFERENCE = "kirak-0123456789abcdef0123456789abcdef"
EMAIL = "bojack@horsinaround.com"
PLAN = "PLN_gx2wn530m0i3w3m"
PLAN_ID = 28
CUSTOMER_ID = 1173
CUSTOMER_CODE = "CUS_xnxdt6s1zg1f4nx"
SUB = "SUB_vsyqdmlzble3uii"
LOOKUP = f"/subscription?customer={CUSTOMER_ID}&plan={PLAN_ID}"
RENEWAL_SUB = "SUB_l07i1s6s39nmytr"
RENEWAL_REF = "rdtmivs7zf"
DISPUTE_REF = "v3mjfgbnc19v97x"
# The first charge's card, as the subscription.create sample carries it.
AUTH = {"authorization_code": "AUTH_96xphygz", "signature": "SIG_uSYN4fv1adlAuoij8QXh", "reusable": True}
OTHER_AUTH = {"authorization_code": "AUTH_older", "signature": "SIG_older"}


def _provider(fake_crud, **overrides):
    config = {"name": "main", "secret_key": SECRET, **overrides}
    return PaystackProvider(config=config, payments=SimpleNamespace(_kirak=fake_crud, logger=MagicMock()))


def _gateway(provider, routes):
    return fake_http(provider, "_paystack_http", routes)


def _row(fake_crud, **fields):
    data = {
        "user_id": "42", "payment_status": "pending", "transaction_id": REFERENCE, "amount": 50000, "quantity": 1,
        "net_amount": 50000, "currency": "NGN", "payment_service": "main", "payment_email": EMAIL,
        "transaction_type": "subscription", "payment_meta": {"subscription_plan_id": PLAN}, "ipn_dump": {}, **fields,
    }
    fake_crud._ids["transactions"] = fake_crud._ids.get("transactions", 0) + 1
    data["id"] = fake_id(fake_crud._ids["transactions"])
    fake_crud.rows("transactions").append(data)
    return data


def _completed_row(fake_crud, **fields):
    """A first charge completed before its subscription could be bound."""
    return _row(fake_crud, **{"payment_status": "completed", "ipn_dump": {
        "reference": REFERENCE, "customer_id": CUSTOMER_ID, "customer_code": CUSTOMER_CODE, "plan_id": PLAN_ID,
        "plan": PLAN, "authorization_code": AUTH["authorization_code"], "authorization_signature": AUTH["signature"],
        "paystack_created_at": "2016-03-19T23:00:00.000Z",
    }, **fields})


def _subscription(fake_crud, code=SUB, **fields):
    data = {
        "user_id": "42", "payment_service": "main", "subscription_id": code, "payment_email": EMAIL, "plan_id": PLAN,
        "quantity": 1, "amount": 50000, "net_amount": 50000, "currency": "NGN", "status": "active", **fields,
    }
    fake_crud._ids["subscriptions"] = fake_crud._ids.get("subscriptions", 0) + 1
    data["id"] = fake_id(fake_crud._ids["subscriptions"])
    fake_crud.rows("subscriptions").append(data)
    return data


def _bound(fake_crud, code=SUB, reference=REFERENCE, **fields):
    """A subscription bound to its first-charge row."""
    row = _completed_row(fake_crud, transaction_id=reference, subscription_id=code)
    _subscription(fake_crud, code, **fields)
    return row


def _params(**overrides):
    return {
        "user_id": "42", "amount": 50000, "currency": "NGN", "name": "Monthly retainer", "type": "subscription",
        "payment_email": EMAIL, "subscription_plan_id": PLAN, **overrides,
    }


def _verified(reference=REFERENCE, amount=50000, plan_code=PLAN, status="success", **extra):
    return {
        "id": 4099260516, "status": status, "reference": reference, "amount": amount, "currency": "NGN",
        "gateway_response": "Successful", "channel": "card", "metadata": "", "createdAt": "2016-03-30T00:00:00.000Z",
        "customer": {"id": CUSTOMER_ID, "email": EMAIL, "customer_code": CUSTOMER_CODE}, "authorization": dict(AUTH),
        "plan": plan_code, "plan_object": {"id": PLAN_ID, "plan_code": plan_code, "amount": 50000, "interval": "monthly"},
        **extra,
    }


def _listed(
    code=SUB, status="active", next_payment_date="2016-04-28T07:00:00.000Z", authorization=None,
    created_at="2016-03-30T00:01:04.000Z",
):
    """One item of GET /subscription (list sample)."""
    return {
        "customer": {"id": CUSTOMER_ID, "customer_code": CUSTOMER_CODE, "email": EMAIL},
        "plan": {"id": PLAN_ID, "plan_code": PLAN, "amount": 50000, "currency": "NGN"},
        "status": status, "quantity": 1, "amount": 50000, "subscription_code": code, "email_token": "d7gofp6yppn3qz7",
        "next_payment_date": next_payment_date, "createdAt": created_at, "authorization": dict(authorization or AUTH),
    }


def _charge_success(reference=REFERENCE, amount=50000):
    return {
        "id": 302961, "status": "success", "reference": reference, "amount": amount, "currency": "NGN",
        "metadata": 0, "customer": {"id": CUSTOMER_ID, "email": EMAIL, "customer_code": CUSTOMER_CODE},
        "plan": {"id": PLAN_ID, "plan_code": PLAN},
    }


def _event_params(event, data):
    body = json.dumps({"event": event, "data": data}).encode("utf-8")
    return _signed(body)


def _signed(body):
    signature = hmac.new(SECRET.encode("utf-8"), body, hashlib.sha512).hexdigest()
    return {"service": "main", "payload": body, "signature": signature, "headers": {"x-paystack-signature": signature}}


def _fixture_params(payment_fixture, name):
    fixture = payment_fixture("paystack", name)
    body = fixture["body"].encode("utf-8")
    return {
        "service": "main", "payload": body, "signature": fixture["headers"]["x-paystack-signature"],
        "headers": fixture["headers"],
    }


def _fixture_data(payment_fixture, name):
    return json.loads(payment_fixture("paystack", name)["body"])["data"]


def _event(provider, result):
    return neutral_event(provider.EVENT_MAP.get(result["data"]["event_type"]))


def _unavailable(status=None):
    details = {"status": status, "body": {}} if status else {}
    return GatewayUnavailable("PAYSTACK", "PAYSTACK request failed", details=details)


class TestInitiateSubscription:
    async def test_initializes_with_the_plan_and_keeps_it_on_the_row(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/transaction/initialize"): {"authorization_url": "https://x", "access_code": "a"}})

        result = await provider.initiate_payment(_params(payment_meta={"order": "o-1"}))

        [call] = calls
        assert call.json["plan"] == PLAN
        assert (call.json["email"], call.json["amount"], call.json["currency"]) == (EMAIL, 50000, "NGN")
        [row] = fake_crud.rows("transactions")
        assert row["transaction_type"] == "subscription"
        assert row["payment_meta"] == {"order": "o-1", "subscription_plan_id": PLAN}
        assert row["transaction_id"] == call.json["reference"]
        assert result["data"]["url"] == "https://x"

    async def test_the_plan_is_required_and_nothing_is_saved(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.initiate_payment(_params(subscription_plan_id=""))

        assert (ei.value.code, ei.value.status_code) == ("MISSING_SUBSCRIPTION_PLAN_ID", 400)
        assert calls == []
        assert fake_crud.rows("transactions") == []

    async def test_the_operation_layer_lets_a_subscription_through(self, fake_crud):
        from kirak.payments.operations.initiate_payment import _initiate_payment

        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/transaction/initialize"): {"authorization_url": "https://x"}})
        module = SimpleNamespace(
            _kirak=fake_crud, _logger=MagicMock(), require_auth=False, _get_provider=lambda name=None: provider,
        )

        result = await _initiate_payment(module, "transactions", _params())

        assert result["data"]["url"] == "https://x"
        assert calls[0].json["plan"] == PLAN


class TestFirstCharge:
    async def test_completes_and_binds_the_subscription_found_by_customer_and_plan(self, fake_crud):
        row = _row(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {
            ("GET", f"/transaction/verify/{REFERENCE}"): _verified(),
            ("GET", LOOKUP): [[_listed()]],
        })

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert [(c.method, c.path) for c in calls] == [("GET", f"/transaction/verify/{REFERENCE}"), ("GET", LOOKUP)]
        data = result["data"]
        assert _event(provider, result) == "payment_completed"
        assert (data["transaction_id"], data["payment_status"], data["amount"], data["subscription_id"]) == (
            row["id"], "completed", 50000, SUB,
        )
        stored = fake_crud.rows("transactions")[0]
        assert (stored["payment_status"], stored["subscription_id"], stored["transaction_id"]) == ("completed", SUB, REFERENCE)
        assert (stored["ipn_dump"]["customer_code"], stored["ipn_dump"]["plan_id"]) == (CUSTOMER_CODE, PLAN_ID)
        assert stored["ipn_dump"]["paystack_created_at"] == "2016-03-30T00:00:00.000Z"
        [subscription] = fake_crud.rows("subscriptions")
        assert (subscription["subscription_id"], subscription["payment_service"], subscription["status"]) == (SUB, "main", "active")
        assert (subscription["plan_id"], subscription["amount"], subscription["currency"]) == (PLAN, 50000, "NGN")
        assert subscription["expires_on"] == datetime(2016, 4, 28, 7, tzinfo=timezone.utc)
        assert (subscription["user_id"], subscription["payment_email"]) == ("42", EMAIL)

    async def test_the_plan_sets_the_amount_recorded(self, fake_crud):
        _row(fake_crud, amount=100, net_amount=100, quantity=2)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified(amount=50000), ("GET", LOOKUP): [[_listed()]]})

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert result["data"]["amount"] == 50000
        stored = fake_crud.rows("transactions")[0]
        assert (stored["amount"], stored["net_amount"], stored["quantity"]) == (50000, 50000, 1)

    async def test_a_subscription_already_held_by_another_row_is_skipped(self, fake_crud):
        _bound(fake_crud, code="SUB_older", reference="kirak-older")
        row = _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {
            ("GET", f"/transaction/verify/{REFERENCE}"): _verified(),
            ("GET", LOOKUP): [[_listed("SUB_older"), _listed(), _listed("SUB_done", status="cancelled")]],
        })

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert result["data"]["subscription_id"] == SUB
        assert fake_crud.rows("transactions")[1]["subscription_id"] == SUB
        assert row["id"] == result["data"]["transaction_id"]

    async def test_two_unbound_subscriptions_are_ambiguous_and_nothing_is_bound(self, fake_crud):
        """Same customer, same plan, two active subscriptions no row of this instance
        holds (another database on the account, or other software): no guess. The
        payment still completes."""
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {
            ("GET", f"/transaction/verify/{REFERENCE}"): _verified(),
            ("GET", LOOKUP): [[_listed("SUB_a"), _listed("SUB_b")]],
        })

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert result["data"]["payment_status"] == "completed"
        assert "subscription_id" not in result["data"]
        stored = fake_crud.rows("transactions")[0]
        assert (stored["payment_status"], stored.get("subscription_id")) == ("completed", None)
        assert fake_crud.rows("subscriptions") == []
        assert "ambiguous" in provider.logger.warning.call_args.args[0]

    async def test_no_subscription_yet_completes_unbound(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified(), ("GET", LOOKUP): [[]]})

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert result["data"]["payment_status"] == "completed"
        assert fake_crud.rows("transactions")[0].get("subscription_id") is None
        assert fake_crud.rows("subscriptions") == []

    @pytest.mark.parametrize("verified", [
        _verified(plan_code="PLN_other"), _verified(plan_code=None, plan_object={}), _verified(reference="kirak-other"),
    ])
    async def test_a_charge_not_on_the_requested_plan_is_not_confirmed(self, fake_crud, verified):
        _row(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): verified})

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert _event(provider, result) is None
        assert len(calls) == 1
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    @pytest.mark.parametrize("error", [_unavailable(), _unavailable(429), _unavailable(503)])
    async def test_an_unknown_lookup_outcome_fails_before_any_write(self, fake_crud, error):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified(), ("GET", LOOKUP): error})

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert ei.value.status_code == 500
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"
        assert fake_crud.rows("subscriptions") == []
        assert fake_crud.rows("webhook_events") == []

    async def test_an_older_unbound_subscription_on_another_card_is_never_bound(self, fake_crud):
        """The customer already has S_old on the plan (outside Kirak, another database,
        or left unbound); the new subscription does not exist yet."""
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {
            ("GET", f"/transaction/verify/{REFERENCE}"): _verified(),
            ("GET", LOOKUP): [[_listed("SUB_old", authorization=OTHER_AUTH)]],
        })

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert result["data"]["payment_status"] == "completed"
        assert "subscription_id" not in result["data"]
        assert fake_crud.rows("transactions")[0].get("subscription_id") is None
        assert fake_crud.rows("subscriptions") == []

    async def test_an_older_subscription_on_the_same_card_is_excluded_by_its_creation_time(self, fake_crud):
        """Compared with the verified transaction's createdAt: both are Paystack clocks."""
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {
            ("GET", f"/transaction/verify/{REFERENCE}"): _verified(),
            ("GET", LOOKUP): [[_listed("SUB_old", created_at="2016-01-02T00:00:00.000Z")]],
        })

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert "subscription_id" not in result["data"]
        assert fake_crud.rows("subscriptions") == []

    async def test_a_missing_transaction_time_is_logged_and_the_card_alone_decides(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        verified = _verified()
        del verified["createdAt"]
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): verified, ("GET", LOOKUP): [[_listed()]]})

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert result["data"]["subscription_id"] == SUB
        assert any("no transaction time" in str(c) for c in provider.logger.info.call_args_list)

    async def test_a_missing_transaction_time_is_logged_once_per_lookup(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        verified = _verified()
        del verified["createdAt"]
        _gateway(provider, {
            ("GET", f"/transaction/verify/{REFERENCE}"): verified,
            ("GET", LOOKUP): [[_listed(), _listed("SUB_second"), _listed("SUB_third")]],
        })

        await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        logged = [c for c in provider.logger.info.call_args_list if "no transaction time" in str(c)]
        assert len(logged) == 1

    async def test_a_subscription_saved_for_another_user_is_not_bound_again(self, fake_crud):
        """A concurrent checkout of another user saved the subscriptions row for this code
        but has not claimed its transaction yet."""
        _row(fake_crud)
        _subscription(fake_crud, user_id="77")
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified(), ("GET", LOOKUP): [[_listed()]]})

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert "subscription_id" not in result["data"]
        assert fake_crud.rows("transactions")[0].get("subscription_id") is None

    async def test_requested_amount_differing_from_the_plan_is_not_used(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {
            ("GET", f"/transaction/verify/{REFERENCE}"): _verified(amount=51000, requested_amount=100),
            ("GET", LOOKUP): [[_listed()]],
        })

        await provider.handle_webhook(_event_params("charge.success", _charge_success(amount=51000)))

        assert fake_crud.rows("transactions")[0]["amount"] == 51000

    async def test_old_and_new_subscriptions_bind_the_new_one(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {
            ("GET", f"/transaction/verify/{REFERENCE}"): _verified(),
            ("GET", LOOKUP): [[
                _listed("SUB_other_card", authorization=OTHER_AUTH),
                _listed("SUB_old_same_card", created_at="2016-01-02T00:00:00.000Z"),
                _listed(),
            ]],
        })

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert result["data"]["subscription_id"] == SUB
        assert [s["subscription_id"] for s in fake_crud.rows("subscriptions")] == [SUB]

    async def test_the_signature_is_compared_when_the_charge_has_no_authorization_code(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        verified = _verified(authorization={"signature": AUTH["signature"]})
        _gateway(provider, {
            ("GET", f"/transaction/verify/{REFERENCE}"): verified,
            ("GET", LOOKUP): [[_listed("SUB_other_card", authorization=OTHER_AUTH), _listed()]],
        })

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert result["data"]["subscription_id"] == SUB
        assert fake_crud.rows("transactions")[0]["ipn_dump"]["authorization_signature"] == AUTH["signature"]

    async def test_a_charge_without_authorization_binds_nothing(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {
            ("GET", f"/transaction/verify/{REFERENCE}"): _verified(authorization={}),
            ("GET", LOOKUP): [[_listed()]],
        })

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert "subscription_id" not in result["data"]

    async def test_a_lost_claim_still_binds_the_row_it_found(self, fake_crud):
        """Another delivery of the same charge completed the row, unbound, between the
        lookup and this delivery's claim."""
        _row(fake_crud)
        provider = _provider(fake_crud)

        async def fake(method, path, *, json=None, allow_no_data=False):
            if path == LOOKUP:
                fake_crud.rows("transactions")[0]["payment_status"] = "completed"
                return [_listed()]
            return _verified()

        provider._paystack_http = AsyncMock(side_effect=fake)

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert result["data"]["already_processed"] is True
        assert result["data"]["subscription_id"] == SUB
        assert fake_crud.rows("transactions")[0]["subscription_id"] == SUB

    async def test_a_lost_claim_never_overwrites_another_binding(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)

        async def fake(method, path, *, json=None, allow_no_data=False):
            if path == LOOKUP:
                fake_crud.rows("transactions")[0].update(payment_status="completed", subscription_id="SUB_first")
                return [_listed()]
            return _verified()

        provider._paystack_http = AsyncMock(side_effect=fake)

        await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert fake_crud.rows("transactions")[0]["subscription_id"] == "SUB_first"

    async def test_requested_amount_is_the_row_amount_when_fees_are_passed_on(self, fake_crud):
        _row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {
            ("GET", f"/transaction/verify/{REFERENCE}"): _verified(amount=51000, requested_amount=50000),
            ("GET", LOOKUP): [[_listed()]],
        })

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success(amount=51000)))

        assert result["data"]["amount"] == 51000
        stored = fake_crud.rows("transactions")[0]
        assert (stored["amount"], stored["net_amount"], stored["ipn_dump"]["gateway_amount"]) == (50000, 50000, 51000)
        assert fake_crud.rows("subscriptions")[0]["amount"] == 50000

    async def test_a_renewal_charge_for_a_bound_subscription_is_logged(self, fake_crud):
        _bound(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})
        renewal = dict(_charge_success(reference="T_renewal", amount=50000), metadata={"invoice_action": "create"})
        renewal["customer"] = dict(renewal["customer"], email=EMAIL.upper())
        renewal["plan"] = {"id": PLAN_ID, "plan_code": PLAN}

        result = await provider.handle_webhook(_event_params("charge.success", renewal))

        assert result["data"]["already_processed"] is True
        assert calls == []
        assert len(fake_crud.rows("transactions")) == 1
        assert "invoice.update" in provider.logger.info.call_args.args[0]
        provider.logger.warning.assert_not_called()

    async def test_any_foreign_charge_on_a_plan_is_logged_at_info_without_a_lookup(self, fake_crud):
        """No subscription of this instance: still logged (info), and nothing is read."""
        provider = _provider(fake_crud)
        _gateway(provider, {})
        fetch = fake_crud.fetch
        models = []

        async def tracking_fetch(model, where=None, **options):
            params = {**(where or {}), **options}
            models.append(model)
            return await fetch(model, where, **options)

        fake_crud.fetch = tracking_fetch

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success(reference="T_renewal")))

        assert result["data"]["already_processed"] is True
        assert "subscriptions" not in models
        provider.logger.warning.assert_not_called()
        assert "invoice.update" in provider.logger.info.call_args.args[0]

    async def test_a_foreign_charge_without_a_plan_is_not_logged(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {})

        await provider.handle_webhook(_event_params("charge.success", dict(_charge_success(reference="T_other"), plan={})))

        assert not any("invoice.update" in str(c.args) for c in provider.logger.info.call_args_list)

    async def test_a_subscription_row_saved_before_the_claim_is_reused_by_the_redelivery(self, fake_crud):
        _row(fake_crud)
        _subscription(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified(), ("GET", LOOKUP): [[_listed()]]})

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert result["data"]["subscription_id"] == SUB
        assert len(fake_crud.rows("subscriptions")) == 1

    async def test_verify_payment_confirms_by_plan(self, fake_crud):
        _row(fake_crud, amount=1)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified()})

        result = await provider.verify_payment({"payment_id": REFERENCE})

        assert result["data"]["status"] == "processing"
        assert fake_crud.rows("transactions")[0]["payment_meta"] == {"subscription_plan_id": PLAN}


class TestSubscriptionCreate:
    async def test_the_documented_event_binds_a_completed_unbound_row(self, fake_crud, payment_fixture):
        row = _completed_row(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("GET", LOOKUP): [[_listed()]]})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_create"))

        assert [(c.method, c.path) for c in calls] == [("GET", LOOKUP)]
        data = result["data"]
        assert _event(provider, result) == "subscription_updated"
        assert (data["subscription_id"], data["transaction_id"], data["user_id"]) == (SUB, row["id"], "42")
        assert fake_crud.rows("transactions")[0]["subscription_id"] == SUB
        [subscription] = fake_crud.rows("subscriptions")
        assert (subscription["subscription_id"], subscription["status"], subscription["amount"]) == (SUB, "active", 50000)

    async def test_already_bound_is_already_processed_without_a_call(self, fake_crud, payment_fixture):
        _bound(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_create"))

        assert result["data"]["already_processed"] is True
        assert calls == []
        assert len(fake_crud.rows("subscriptions")) == 1

    async def test_an_ambiguous_lookup_binds_nothing(self, fake_crud, payment_fixture):
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", LOOKUP): [[_listed(), _listed("SUB_other")]]})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_create"))

        assert result["data"]["already_processed"] is True
        assert fake_crud.rows("transactions")[0].get("subscription_id") is None
        assert fake_crud.rows("subscriptions") == []

    async def test_two_candidate_rows_are_ambiguous(self, fake_crud, payment_fixture):
        _completed_row(fake_crud)
        _completed_row(fake_crud, transaction_id="kirak-second")
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_create"))

        assert result["data"]["already_processed"] is True
        assert calls == []
        assert [r.get("subscription_id") for r in fake_crud.rows("transactions")] == [None, None]

    @pytest.mark.parametrize("fields", [
        {"payment_service": "other"}, {"payment_email": "someone@else.com"}, {"payment_status": "failed"},
        {"payment_meta": {"subscription_plan_id": "PLN_other"}}, {"transaction_type": "one_time"},
        {"ipn_dump": {"customer_code": CUSTOMER_CODE, "authorization_code": "AUTH_other"}},
        {"ipn_dump": {
            "customer_code": CUSTOMER_CODE, "authorization_code": AUTH["authorization_code"],
            "paystack_created_at": "2016-03-21T00:00:00.000Z",
        }},
    ])
    async def test_no_matching_row_is_foreign(self, fake_crud, payment_fixture, fields):
        _completed_row(fake_crud, **fields)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_create"))

        assert result["data"]["already_processed"] is True
        assert _event(provider, result) == "subscription_updated"
        assert calls == []
        assert fake_crud.rows("subscriptions") == []

    @pytest.mark.parametrize("status", ["pending", "processing"])
    async def test_a_first_charge_not_completed_yet_makes_the_event_redeliver(self, fake_crud, payment_fixture, status):
        _row(fake_crud, payment_status=status, payment_email=EMAIL.upper())
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_create"))

        assert ei.value.status_code == 500
        assert calls == []
        assert fake_crud.rows("webhook_events") == []

    @pytest.mark.parametrize("as_stored", [lambda d: d, lambda d: d.isoformat()])
    async def test_a_recent_pending_row_in_a_non_utc_zone_is_waited_for(self, fake_crud, payment_fixture, as_stored):
        """created_at is naive in the database's zone; the 48 h window absorbs any offset.
        The CRUD fetch returns it as a naive ISO string."""
        _row(fake_crud, created_at=as_stored(datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1)))
        provider = _provider(fake_crud)
        _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_create"))

        assert "may belong to a first charge" in str(ei.value)

    @pytest.mark.parametrize("created_at", [
        datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=3), datetime(2016, 3, 21, tzinfo=timezone.utc),
        (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=3)).isoformat(),
    ], ids=["naive", "aware", "iso_string"])  # fixed ids: pytest-xdist workers must collect the same names
    async def test_an_old_abandoned_pending_row_does_not_block(self, fake_crud, payment_fixture, created_at):
        _row(fake_crud, created_at=created_at)
        provider = _provider(fake_crud)
        _gateway(provider, {})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_create"))

        assert result["data"]["already_processed"] is True

    async def test_bound_rows_do_not_use_up_the_fetch_limit(self, fake_crud, payment_fixture):
        for n in range(12):
            _completed_row(fake_crud, transaction_id=f"kirak-bound{n}", subscription_id=f"SUB_b{n}")
        row = _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", LOOKUP): [[_listed()]]})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_create"))

        assert (result["data"]["subscription_id"], result["data"]["transaction_id"]) == (SUB, row["id"])

    async def test_the_email_is_matched_without_case(self, fake_crud, payment_fixture):
        _completed_row(fake_crud, payment_email="BoJack@HorsinAround.com")
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", LOOKUP): [[_listed()]]})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_create"))

        assert result["data"]["subscription_id"] == SUB

    async def test_the_lookup_applies_the_same_card_filter(self, fake_crud, payment_fixture):
        """An older subscription on another card does not make the event ambiguous."""
        _completed_row(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", LOOKUP): [[_listed("SUB_old", authorization=OTHER_AUTH), _listed()]]})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_create"))

        assert result["data"]["subscription_id"] == SUB

    async def test_a_charge_that_found_nothing_is_bound_by_the_later_create(self, fake_crud, payment_fixture):
        _row(fake_crud)
        provider = _provider(fake_crud)
        # The charge's transaction was created just before the documented subscription.
        _gateway(provider, {
            ("GET", f"/transaction/verify/{REFERENCE}"): _verified(createdAt="2016-03-20T00:20:00.000Z"),
            ("GET", LOOKUP): [[], [_listed()]],
        })

        completed = await provider.handle_webhook(_event_params("charge.success", _charge_success()))
        created = await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_create"))

        assert "subscription_id" not in completed["data"]
        assert created["data"]["subscription_id"] == SUB
        assert fake_crud.rows("transactions")[0]["subscription_id"] == SUB


class TestRenewals:
    def _setup(self, fake_crud, **subscription_fields):
        return _bound(fake_crud, code=RENEWAL_SUB, **subscription_fields)

    async def test_the_documented_invoice_update_records_one_renewal(self, fake_crud, payment_fixture):
        initial = self._setup(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("GET", f"/transaction/verify/{RENEWAL_REF}"): _verified(reference=RENEWAL_REF)})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "invoice_update"))

        assert [(c.method, c.path) for c in calls] == [("GET", f"/transaction/verify/{RENEWAL_REF}")]
        data = result["data"]
        assert _event(provider, result) == "subscription_renewed"
        assert (data["subscription_id"], data["payment_status"], data["amount"], data["currency"], data["user_id"]) == (
            RENEWAL_SUB, "completed", 50000, "NGN", "42",
        )
        renewal = fake_crud.rows("transactions")[1]
        assert data["transaction_id"] == renewal["id"]
        assert (renewal["transaction_id"], renewal["transaction_type"], renewal["subscription_id"]) == (
            RENEWAL_REF, "subscription_renewal", RENEWAL_SUB,
        )
        assert (renewal["payment_status"], renewal["amount"], renewal["payment_service"], renewal["user_id"]) == (
            "completed", 50000, "main", initial["user_id"],
        )
        subscription = fake_crud.rows("subscriptions")[0]
        assert subscription["expires_on"] == datetime(2016, 5, 19, 7, tzinfo=timezone.utc)

    async def test_renewal_exactly_once_across_invoice_update_charge_success_and_redelivery(self, fake_crud, payment_fixture):
        self._setup(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{RENEWAL_REF}"): _verified(reference=RENEWAL_REF)})
        invoice = _fixture_data(payment_fixture, "invoice_update")
        renewal_charge = dict(_charge_success(reference=RENEWAL_REF), metadata={"invoice_action": "create"})

        early_charge = await provider.handle_webhook(_event_params("charge.success", renewal_charge))
        renewed = await provider.handle_webhook(_fixture_params(payment_fixture, "invoice_update"))
        late_charge = await provider.handle_webhook(_event_params("charge.success", dict(renewal_charge, id=1)))
        redelivered = await provider.handle_webhook(_event_params("invoice.update", dict(invoice, domain="live")))

        assert early_charge["data"]["already_processed"] is True
        assert _event(provider, renewed) == "subscription_renewed"
        assert late_charge["data"]["already_processed"] is True
        assert redelivered["data"]["already_processed"] is True
        assert [r["transaction_type"] for r in fake_crud.rows("transactions")] == ["subscription", "subscription_renewal"]
        assert provider._paystack_http.await_count == 1

    async def test_concurrent_invoice_updates_record_one_renewal(self, fake_crud, payment_fixture):
        self._setup(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{RENEWAL_REF}"): _verified(reference=RENEWAL_REF)})
        invoice = _fixture_data(payment_fixture, "invoice_update")
        own_transaction = provider._own_transaction

        async def racing_lookup(reference):
            # Both deliveries look before either inserts.
            if reference == RENEWAL_REF:
                return None
            return await own_transaction(reference)

        provider._own_transaction = racing_lookup
        first = await provider.handle_webhook(_fixture_params(payment_fixture, "invoice_update"))
        second = await provider.handle_webhook(_event_params("invoice.update", dict(invoice, domain="live")))

        assert _event(provider, first) == "subscription_renewed"
        assert second["data"]["already_processed"] is True
        assert [r["transaction_type"] for r in fake_crud.rows("transactions")] == ["subscription", "subscription_renewal"]

    @pytest.mark.parametrize("status", ["failed", "abandoned", "ongoing"])
    async def test_a_renewal_verify_does_not_report_paid_raises_and_records_nothing(self, fake_crud, payment_fixture, status):
        self._setup(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{RENEWAL_REF}"): _verified(reference=RENEWAL_REF, status=status)})

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_fixture_params(payment_fixture, "invoice_update"))

        assert ei.value.status_code == 500
        assert len(fake_crud.rows("transactions")) == 1
        assert fake_crud.rows("webhook_events") == []

    async def test_an_unknown_verify_outcome_raises_and_records_nothing(self, fake_crud, payment_fixture):
        self._setup(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{RENEWAL_REF}"): _unavailable(502)})

        with pytest.raises(KirakException):
            await provider.handle_webhook(_fixture_params(payment_fixture, "invoice_update"))

        assert len(fake_crud.rows("transactions")) == 1
        assert fake_crud.rows("subscriptions")[0].get("expires_on") is None

    async def test_a_verified_reference_that_differs_records_nothing(self, fake_crud, payment_fixture):
        self._setup(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{RENEWAL_REF}"): _verified(reference="other")})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "invoice_update"))

        assert _event(provider, result) is None
        assert len(fake_crud.rows("transactions")) == 1

    async def test_an_unpaid_invoice_update_records_nothing(self, fake_crud, payment_fixture):
        self._setup(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})
        invoice = dict(_fixture_data(payment_fixture, "invoice_update"), paid=False, status="failed")

        result = await provider.handle_webhook(_event_params("invoice.update", invoice))

        assert _event(provider, result) is None
        assert calls == []
        assert len(fake_crud.rows("transactions")) == 1

    async def test_the_first_charge_reference_is_not_a_renewal(self, fake_crud, payment_fixture):
        self._setup(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})
        invoice = _fixture_data(payment_fixture, "invoice_update")
        invoice["transaction"]["reference"] = REFERENCE

        result = await provider.handle_webhook(_event_params("invoice.update", invoice))

        assert result["data"]["already_processed"] is True
        assert calls == []
        assert len(fake_crud.rows("transactions")) == 1

    async def test_a_renewal_reactivates_a_past_due_subscription(self, fake_crud, payment_fixture):
        self._setup(fake_crud, status="past_due")
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{RENEWAL_REF}"): _verified(reference=RENEWAL_REF)})

        await provider.handle_webhook(_fixture_params(payment_fixture, "invoice_update"))

        assert fake_crud.rows("subscriptions")[0]["status"] == "active"

    async def test_a_renewal_reactivates_a_non_renewing_subscription(self, fake_crud, payment_fixture):
        """Paystack charges a non-renewing subscription only after it was re-enabled."""
        self._setup(fake_crud, status="active")
        fake_crud.rows("subscriptions")[0]["cancel_at_period_end"] = True
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{RENEWAL_REF}"): _verified(reference=RENEWAL_REF)})

        await provider.handle_webhook(_fixture_params(payment_fixture, "invoice_update"))

        row = fake_crud.rows("subscriptions")[0]
        assert (row["status"], row["cancel_at_period_end"]) == ("active", False)

    async def test_a_disable_between_read_and_write_is_not_revived(self, fake_crud, payment_fixture):
        self._setup(fake_crud, status="active")
        fake_crud.rows("subscriptions")[0]["cancel_at_period_end"] = True
        provider = _provider(fake_crud)

        async def disable_meanwhile(method, path, *, json=None, allow_no_data=False):
            fake_crud.rows("subscriptions")[0]["status"] = "canceled"
            return _verified(reference=RENEWAL_REF)

        provider._paystack_http = AsyncMock(side_effect=disable_meanwhile)

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "invoice_update"))

        assert _event(provider, result) == "subscription_renewed"
        assert fake_crud.rows("subscriptions")[0]["status"] == "canceled"

    async def test_a_renewal_never_revives_a_cancelled_subscription(self, fake_crud, payment_fixture):
        self._setup(fake_crud, status="canceled")
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{RENEWAL_REF}"): _verified(reference=RENEWAL_REF)})

        await provider.handle_webhook(_fixture_params(payment_fixture, "invoice_update"))

        assert fake_crud.rows("subscriptions")[0]["status"] == "canceled"

    @pytest.mark.parametrize("later", [datetime(2016, 6, 19, 7, tzinfo=timezone.utc), "2016-06-19T07:00:00"])
    async def test_an_older_invoice_never_moves_expires_on_back(self, fake_crud, payment_fixture, later):
        """The CRUD fetch returns expires_on as a naive ISO string (UTC)."""
        self._setup(fake_crud, expires_on=later)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{RENEWAL_REF}"): _verified(reference=RENEWAL_REF)})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "invoice_update"))

        assert _event(provider, result) == "subscription_renewed"
        assert fake_crud.rows("subscriptions")[0]["expires_on"] == later

    async def test_a_later_invoice_moves_a_naive_iso_expires_on_forward(self, fake_crud, payment_fixture):
        self._setup(fake_crud, expires_on="2016-04-19T07:00:00")
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{RENEWAL_REF}"): _verified(reference=RENEWAL_REF)})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "invoice_update"))

        assert _event(provider, result) == "subscription_renewed"
        assert fake_crud.rows("subscriptions")[0]["expires_on"] == datetime(2016, 5, 19, 7, tzinfo=timezone.utc)

    async def test_the_subscription_amount_excludes_fees_passed_to_the_customer(self, fake_crud, payment_fixture):
        """As for the first charge: requested_amount when it equals the plan's amount."""
        self._setup(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{RENEWAL_REF}"): _verified(
            reference=RENEWAL_REF, amount=51000, requested_amount=50000,
        )})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "invoice_update"))

        assert result["data"]["amount"] == 51000
        assert fake_crud.rows("subscriptions")[0]["amount"] == 50000

    async def test_a_requested_amount_differing_from_the_plan_is_not_used_for_the_subscription(
        self, fake_crud, payment_fixture,
    ):
        self._setup(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{RENEWAL_REF}"): _verified(
            reference=RENEWAL_REF, amount=51000, requested_amount=100,
        )})

        await provider.handle_webhook(_fixture_params(payment_fixture, "invoice_update"))

        assert fake_crud.rows("subscriptions")[0]["amount"] == 51000

    async def test_an_off_grid_xof_renewal_is_recorded_not_looped(self, fake_crud, payment_fixture):
        self._setup(fake_crud, amount=1500, net_amount=1500, currency="XOF")
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{RENEWAL_REF}"): _verified(
            reference=RENEWAL_REF, amount=152350, currency="XOF",
        )})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "invoice_update"))

        assert (result["data"]["amount"], result["data"]["currency"]) == (1500, "XOF")
        assert fake_crud.rows("transactions")[1]["ipn_dump"]["gateway_amount"] == 152350

    async def test_a_subscription_bound_only_in_subscriptions_still_renews(self, fake_crud, payment_fixture):
        """Half-bound: the subscriptions row was saved but the first charge's row never
        took the code. Renewals resolve through subscriptions, like status events."""
        _completed_row(fake_crud)
        _subscription(fake_crud, RENEWAL_SUB)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{RENEWAL_REF}"): _verified(reference=RENEWAL_REF)})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "invoice_update"))

        assert _event(provider, result) == "subscription_renewed"
        renewal = fake_crud.rows("transactions")[1]
        assert (renewal["transaction_id"], renewal["subscription_id"], renewal["user_id"]) == (RENEWAL_REF, RENEWAL_SUB, "42")

    async def test_a_failed_renewal_row_write_is_recorded_once_by_the_redelivery(self, fake_crud, payment_fixture):
        self._setup(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{RENEWAL_REF}"): _verified(reference=RENEWAL_REF)})
        create = fake_crud.create
        failed = []

        async def fail_once(model, data, **options):
            if model == "transactions" and not failed:
                failed.append(model)
                raise RuntimeError("database unavailable")
            return await create(model, data, **options)

        fake_crud.create = fail_once
        invoice = _fixture_data(payment_fixture, "invoice_update")

        with pytest.raises(KirakException):
            await provider.handle_webhook(_fixture_params(payment_fixture, "invoice_update"))
        assert fake_crud.rows("subscriptions")[0]["expires_on"] == datetime(2016, 5, 19, 7, tzinfo=timezone.utc)
        again = await provider.handle_webhook(_fixture_params(payment_fixture, "invoice_update"))
        repeat = await provider.handle_webhook(_event_params("invoice.update", dict(invoice, domain="live")))

        assert _event(provider, again) == "subscription_renewed"
        assert repeat["data"]["already_processed"] is True
        assert [r["transaction_type"] for r in fake_crud.rows("transactions")] == ["subscription", "subscription_renewal"]

    @pytest.mark.parametrize("setup", ["none", "other_instance", "unbound"])
    async def test_a_foreign_subscription_is_acknowledged_without_a_call(self, fake_crud, payment_fixture, setup):
        if setup == "other_instance":
            _bound(fake_crud, code=RENEWAL_SUB, payment_service="other")
            fake_crud.rows("transactions")[0]["payment_service"] = "other"
        if setup == "unbound":
            _completed_row(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "invoice_update"))

        assert result["data"]["already_processed"] is True
        assert calls == []
        assert all(r["transaction_type"] == "subscription" for r in fake_crud.rows("transactions"))


class TestStatusEvents:
    async def test_the_documented_payment_failed_is_past_due(self, fake_crud, payment_fixture):
        _bound(fake_crud, code="SUB_f7ct8g01mtcjf78")
        provider = _provider(fake_crud)

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "invoice_payment_failed"))

        assert _event(provider, result) == "subscription_past_due"
        assert (result["data"]["subscription_id"], result["data"]["subscription_status"]) == ("SUB_f7ct8g01mtcjf78", "past_due")
        assert fake_crud.rows("subscriptions")[0]["status"] == "past_due"

    async def test_a_repeated_payment_failed_reports_nothing(self, fake_crud, payment_fixture):
        _bound(fake_crud, code="SUB_f7ct8g01mtcjf78", status="past_due")
        provider = _provider(fake_crud)

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "invoice_payment_failed"))

        assert result["data"]["already_processed"] is True

    async def test_the_documented_not_renew_is_an_update(self, fake_crud, payment_fixture):
        _bound(fake_crud, code="SUB_d638sdiWAio7jnl")
        provider = _provider(fake_crud)

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_not_renew"))

        assert _event(provider, result) == "subscription_updated"
        row = fake_crud.rows("subscriptions")[0]
        assert (row["status"], row["cancel_at_period_end"]) == ("active", True)

    async def test_a_not_renew_without_a_status_is_non_renewing(self, fake_crud):
        """As a disable without a status is CANCELED: the event itself says what happened."""
        _bound(fake_crud)
        provider = _provider(fake_crud)

        result = await provider.handle_webhook(_event_params("subscription.not_renew", {"subscription_code": SUB}))

        assert _event(provider, result) == "subscription_updated"
        row = fake_crud.rows("subscriptions")[0]
        assert (row["status"], row["cancel_at_period_end"]) == ("active", True)

    async def test_the_documented_disable_is_a_cancellation(self, fake_crud, payment_fixture):
        _bound(fake_crud)
        provider = _provider(fake_crud)

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_disable"))

        assert _event(provider, result) == "subscription_cancelled"
        assert fake_crud.rows("subscriptions")[0]["status"] == "canceled"

    async def test_a_disabled_subscription_is_never_changed_again(self, fake_crud, payment_fixture):
        _bound(fake_crud, code="SUB_d638sdiWAio7jnl", status="canceled")
        provider = _provider(fake_crud)

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "subscription_not_renew"))

        assert result["data"]["already_processed"] is True
        assert fake_crud.rows("subscriptions")[0]["status"] == "canceled"

    async def test_a_cancelled_disable_is_stored_cancelled(self, fake_crud):
        _bound(fake_crud)
        provider = _provider(fake_crud)

        await provider.handle_webhook(_event_params("subscription.disable", {"subscription_code": SUB, "status": "cancelled"}))

        assert fake_crud.rows("subscriptions")[0]["status"] == "canceled"

    @pytest.mark.parametrize("name", ["invoice_payment_failed", "subscription_not_renew", "subscription_disable"])
    async def test_foreign_subscription_events_change_nothing(self, fake_crud, payment_fixture, name):
        code = _fixture_data(payment_fixture, name).get("subscription_code") or "SUB_f7ct8g01mtcjf78"
        _subscription(fake_crud, code, payment_service="other")
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, name))

        assert result["data"]["already_processed"] is True
        assert calls == []
        assert fake_crud.rows("subscriptions")[0]["status"] == "active"

    async def test_expiring_cards_is_only_acknowledged(self, fake_crud):
        _bound(fake_crud)
        provider = _provider(fake_crud)
        body = json.dumps({"event": "subscription.expiring_cards", "data": [
            {"expiry_date": "12/2021", "subscription": {"subscription_code": SUB}},
        ]}).encode("utf-8")

        result = await provider.handle_webhook(_signed(body))

        assert _event(provider, result) is None
        assert fake_crud.rows("subscriptions")[0]["status"] == "active"


class TestCancel:
    async def test_fetches_the_email_token_and_disables(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {
            ("GET", f"/subscription/{SUB}"): _listed(),
            ("POST", "/subscription/disable"): None,
        })

        result = await provider.cancel_subscription({"subscription_id": SUB})

        assert [(c.method, c.path) for c in calls] == [("GET", f"/subscription/{SUB}"), ("POST", "/subscription/disable")]
        assert calls[1].json == {"code": SUB, "token": "d7gofp6yppn3qz7"}
        assert calls[1].allow_no_data is True
        assert result["data"] == {"subscription_id": SUB, "status": "canceled"}

    async def test_at_period_end_is_not_supported(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.cancel_subscription({"subscription_id": SUB, "at_period_end": True})

        assert (ei.value.code, ei.value.status_code) == ("NOT_SUPPORTED", 501)
        assert calls == []

    async def test_a_subscription_without_email_token_is_not_disabled(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("GET", f"/subscription/{SUB}"): dict(_listed(), email_token=None)})

        with pytest.raises(GatewayUnavailable):
            await provider.cancel_subscription({"subscription_id": SUB})

        assert len(calls) == 1

    async def test_a_refused_disable_propagates(self, fake_crud):
        provider = _provider(fake_crud)
        error = KirakException("PAYSTACK gateway returned 400", code="PAYSTACK_ERROR", status_code=400, details={
            "status": 400, "body": {"status": False, "message": "Subscription with code not found or already inactive"},
        })
        _gateway(provider, {("GET", f"/subscription/{SUB}"): _listed(), ("POST", "/subscription/disable"): error})

        with pytest.raises(KirakException) as ei:
            await provider.cancel_subscription({"subscription_id": SUB})

        assert ei.value.code == "PAYSTACK_ERROR"

    async def test_update_and_pause_are_not_supported(self, fake_crud):
        from kirak.payments.operations.capabilities import _pause_subscription, _update_subscription

        provider = _provider(fake_crud)
        payments = SimpleNamespace(_get_provider=lambda name=None: provider, _logger=MagicMock(), require_auth=False)

        for operation, params in ((_update_subscription, {"new_plan_id": "PLN_x"}), (_pause_subscription, {})):
            with pytest.raises(KirakException) as ei:
                await operation(payments, "payments", {"subscription_id": SUB, **params},
                                {"role": "system", "user_id": None, "token": None})
            assert (ei.value.code, ei.value.status_code) == ("NOT_SUPPORTED", 501)


class TestBillingPortal:
    async def test_returns_the_manage_link_of_the_newest_live_subscription(self, fake_crud):
        _subscription(fake_crud, "SUB_old")
        _subscription(fake_crud, "SUB_other_instance", payment_service="other")
        _subscription(fake_crud, "SUB_cancelled", status="canceled")
        _subscription(fake_crud, SUB)
        _subscription(fake_crud, "SUB_complete", status="canceled")
        provider = _provider(fake_crud)
        link = "https://paystack.com/manage/subscriptions/qlgwhpyq1ts9nsw?subscription_token=t"
        calls = _gateway(provider, {("GET", f"/subscription/{SUB}/manage/link"): {"link": link}})

        result = await provider.get_billing_portal({"user_id": "42"})

        assert [(c.method, c.path) for c in calls] == [("GET", f"/subscription/{SUB}/manage/link")]
        assert result["data"] == {"portal_url": link, "subscription_id": SUB}

    async def test_no_live_subscription_is_404(self, fake_crud):
        _subscription(fake_crud, status="canceled")
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.get_billing_portal({"user_id": "42"})

        assert (ei.value.code, ei.value.status_code) == ("NO_ACTIVE_SUBSCRIPTION", 404)
        assert calls == []

    async def test_a_reply_without_link_is_an_unknown_outcome(self, fake_crud):
        _subscription(fake_crud)
        provider = _provider(fake_crud)
        _gateway(provider, {("GET", f"/subscription/{SUB}/manage/link"): {}})

        with pytest.raises(GatewayUnavailable):
            await provider.get_billing_portal({"user_id": "42"})


class TestDisputes:
    async def test_get_dispute_reads_it(self, fake_crud):
        provider = _provider(fake_crud)
        dispute = {"id": 2867, "status": "archived", "transaction": {"reference": "asjck8gf76zd1dr"}}
        calls = _gateway(provider, {("GET", "/dispute/2867"): dispute})

        result = await provider.get_dispute({"dispute_id": 2867})

        assert [(c.method, c.path) for c in calls] == [("GET", "/dispute/2867")]
        assert result["data"] == {"dispute_id": 2867, "status": "archived", "dispute": dispute}

    async def test_evidence_submission_is_not_supported(self, fake_crud):
        from kirak.payments.operations.capabilities import _submit_dispute_evidence

        provider = _provider(fake_crud)
        payments = SimpleNamespace(_get_provider=lambda name=None: provider, _logger=MagicMock(), require_auth=False)

        with pytest.raises(KirakException) as ei:
            await _submit_dispute_evidence(payments, "payments", {"dispute_id": "358950", "evidence": {}},
                                           {"role": "system", "user_id": None, "token": None})

        assert (ei.value.code, ei.value.status_code) == ("NOT_SUPPORTED", 501)

    async def test_the_documented_dispute_create_is_reported_without_a_write(self, fake_crud, payment_fixture):
        row = _row(fake_crud, transaction_id=DISPUTE_REF, payment_status="completed", transaction_type="one_time")
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "charge_dispute_create"))

        data = result["data"]
        assert _event(provider, result) == "dispute_created"
        assert (data["dispute_id"], data["dispute_status"], data["transaction_id"], data["user_id"]) == (
            358950, "awaiting-merchant-feedback", row["id"], "42",
        )
        assert (data["amount"], data["currency"]) == (5800, "NGN")
        assert calls == []
        stored = fake_crud.rows("transactions")[0]
        assert (stored["payment_status"], stored["ipn_dump"]) == ("completed", {})

    @pytest.mark.parametrize("event", ["charge.dispute.remind", "charge.dispute.resolve"])
    async def test_remind_and_resolve_are_updates(self, fake_crud, payment_fixture, event):
        _row(fake_crud, transaction_id=DISPUTE_REF, payment_status="completed")
        provider = _provider(fake_crud)
        dispute = dict(_fixture_data(payment_fixture, "charge_dispute_create"), status="resolved", resolution="merchant-accepted")

        result = await provider.handle_webhook(_event_params(event, dispute))

        assert _event(provider, result) == "dispute_updated"
        assert (result["data"]["dispute_status"], result["data"]["resolution"]) == ("resolved", "merchant-accepted")

    @pytest.mark.parametrize("refund_amount, currency, expected", [
        ("150000", "XOF", (1500, "XOF")), (None, "NGN", None), (5800, None, None),
    ])
    async def test_the_dispute_amount_uses_its_own_currency(self, fake_crud, payment_fixture, refund_amount, currency, expected):
        _row(fake_crud, transaction_id=DISPUTE_REF, payment_status="completed")
        provider = _provider(fake_crud)
        dispute = dict(_fixture_data(payment_fixture, "charge_dispute_create"), refund_amount=refund_amount, currency=currency)

        result = await provider.handle_webhook(_event_params("charge.dispute.create", dispute))

        data = result["data"]
        assert ((data["amount"], data["currency"]) if "amount" in data else None) == expected

    async def test_a_dispute_on_a_renewal_is_matched_by_its_reference(self, fake_crud, payment_fixture):
        _bound(fake_crud)
        renewal = _row(fake_crud, transaction_id=DISPUTE_REF, payment_status="completed", transaction_type="subscription_renewal")
        provider = _provider(fake_crud)

        result = await provider.handle_webhook(_fixture_params(payment_fixture, "charge_dispute_create"))

        assert result["data"]["transaction_id"] == renewal["id"]

    @pytest.mark.parametrize("event", ["charge.dispute.create", "charge.dispute.remind", "charge.dispute.resolve"])
    async def test_a_foreign_dispute_is_acknowledged(self, fake_crud, payment_fixture, event):
        _row(fake_crud, transaction_id=DISPUTE_REF, payment_status="completed", payment_service="other")
        provider = _provider(fake_crud)

        result = await provider.handle_webhook(_event_params(event, _fixture_data(payment_fixture, "charge_dispute_create")))

        assert result["data"]["already_processed"] is True
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"


class TestCapabilities:
    def test_capabilities(self, fake_crud):
        assert PaystackProvider.SUPPORTS_SUBSCRIPTIONS is True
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
            "name": "main", "type": "paystack",
            "capabilities": [
                "billing_portal", "dispute_read", "off_session", "payment_methods", "subscription_cancel",
                "subscriptions",
            ],
        }]

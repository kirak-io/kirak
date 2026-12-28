# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Paystack saved cards (reusable authorizations) and charge_off_session
(POST /transaction/charge_authorization). Only the _paystack_http seam is mocked.

Facts from Paystack's docs: a card is reused only when authorization.reusable is true; only the email
the authorization was created with can charge it; the card signature is stable per
card; charge_authorization takes authorization_code, email, amount (subunits),
currency, reference and stringified metadata and answers with the transaction; a
challenged card answers paused + authorization_url; a decline is either a 200 with
status failed or a 400; POST /customer/authorization/deactivate answers with no data
and 404 for an unknown code. Responses follow the samples of
github.com/PaystackOSS/doc-code-snippets (src/api/transactions/verify,
charge-authorization, src/api/customers/deactivate-authorization).
"""
import hashlib
import hmac
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kirak.core.exceptions import KirakException
from kirak.payments.operations.payment_methods import _charge_off_session, _replay
from kirak.payments.operations.webhook import neutral_event
from kirak.payments.services.paystack import PaystackProvider
from kirak.payments.utils import method_store
from kirak.core.http import GatewayUnavailable
from tests.test_payments.conftest import FakeCrud, fake_http, fake_id

SECRET = "sk_test_kirakfixturesecret"
REFERENCE = "kirak-0123456789abcdef0123456789abcdef"
EMAIL = "buyer@example.com"
CUSTOMER_CODE = "CUS_1rkzaqsv4rrhqo6"
AUTH_CODE = "AUTH_8dfhjjdt"
SIGNATURE = "SIG_idyuhgd87dUYSHO92D"
CONSENT = {"text_version": "v1", "agreed_at": "2026-09-24T00:00:00+00:00", "ip": "1.2.3.4"}
CHARGE = ("POST", "/transaction/charge_authorization")
DEACTIVATE = ("POST", "/customer/authorization/deactivate")
CHALLENGE_URL = "https://checkout.paystack.com/resume/0744ub5w7odhhlm"
ADMIN = {"role": "admin", "user_id": "1"}


def _provider(fake_crud, name="main"):
    config = {"name": name, "secret_key": SECRET}
    return PaystackProvider(config=config, payments=SimpleNamespace(_kirak=fake_crud, logger=MagicMock()))


def _gateway(provider, routes):
    return fake_http(provider, "_paystack_http", routes)


def _echo(**extra):
    """A charge_authorization answer for whatever reference was sent."""
    return lambda body: _charged(body["reference"], **extra)


def _paused_echo(body):
    return _paused(body["reference"])


def _reference(fake_crud):
    """The reference charge_off_session stored on its (only) off-session row."""
    [row] = [r for r in fake_crud.rows("transactions") if r.get("transaction_type") == "off_session"]
    return row["transaction_id"]


def _authorization(**overrides):
    """The authorization object of the verify sample."""
    return {
        "authorization_code": AUTH_CODE, "bin": "408408", "last4": "4081", "exp_month": "12", "exp_year": "2030",
        "channel": "card", "card_type": "visa ", "bank": "TEST BANK", "country_code": "NG", "brand": "visa",
        "reusable": True, "signature": SIGNATURE, "account_name": None, **overrides,
    }


def _verified(reference=REFERENCE, amount=1050, status="success", authorization=None, **extra):
    return {
        "id": 4099260516, "status": status, "reference": reference, "amount": amount, "currency": "NGN",
        "gateway_response": "Successful", "channel": "card", "metadata": "",
        "customer": {"id": 181873746, "email": EMAIL, "customer_code": CUSTOMER_CODE},
        "authorization": _authorization() if authorization is None else authorization,
        "plan": None, "plan_object": {}, **extra,
    }


def _saving_row(fake_crud, **fields):
    """A one-time checkout row whose buyer asked to save the card."""
    data = {
        "user_id": "42", "payment_status": "pending", "transaction_id": REFERENCE, "amount": 1050, "quantity": 1,
        "net_amount": 1050, "currency": "NGN", "payment_service": "main", "payment_email": EMAIL,
        "transaction_type": "one_time", "payment_meta": {"save_payment_method": True, "consent": CONSENT},
        "ipn_dump": {}, **fields,
    }
    fake_crud._ids["transactions"] = fake_crud._ids.get("transactions", 0) + 1
    data["id"] = fake_id(fake_crud._ids["transactions"])
    fake_crud.rows("transactions").append(data)
    return data


def _method(fake_crud, service="main", code=AUTH_CODE, signature=SIGNATURE, status="active", email=EMAIL):
    row = {
        "method_key": f"{service}:{code}", "user_id": "42", "payment_service": service, "gateway_method_id": code,
        "gateway_customer_id": CUSTOMER_CODE, "method_type": "card", "brand": "visa", "last4": "4081",
        "status": status, "is_default": status == "active", "meta": {"signature": signature, "email": email},
    }
    fake_crud._ids["payment_methods"] = fake_crud._ids.get("payment_methods", 0) + 1
    row["id"] = fake_id(fake_crud._ids["payment_methods"])
    fake_crud.rows("payment_methods").append(row)
    return row


def _subscribed(fake_crud, status, authorization_code=AUTH_CODE, service="main"):
    """A subscription of user 42 and its first-charge row, paid with authorization_code."""
    code = "SUB_vsyqdmlzble3uii"
    fake_crud._ids["subscriptions"] = fake_crud._ids.get("subscriptions", 0) + 1
    fake_crud.rows("subscriptions").append({
        "id": fake_crud._ids["subscriptions"], "user_id": "42", "payment_service": service,
        "subscription_id": code, "status": status,
    })
    fake_crud._ids["transactions"] = fake_crud._ids.get("transactions", 0) + 1
    fake_crud.rows("transactions").append({
        "id": fake_crud._ids["transactions"], "user_id": "42", "payment_status": "completed",
        "transaction_id": REFERENCE, "transaction_type": "subscription", "subscription_id": code,
        "payment_service": service, "ipn_dump": {"authorization_code": authorization_code},
    })


def _charge_params(fake_crud, **overrides):
    methods = fake_crud.rows("payment_methods")
    method = methods[0] if methods else _method(fake_crud)
    return {
        "user_id": "42", "amount": 150000, "currency": "NGN", "name": "Usage", "idempotency_key": "k1",
        "initiated_by": {"role": "system", "user_id": None}, "method": dict(method), **overrides,
    }


def _charged(reference, status="success", **extra):
    """The charge_authorization response sample (data)."""
    return {
        "amount": 150000, "currency": "NGN", "transaction_date": "2026-09-25T10:00:00.000Z", "status": status,
        "reference": reference, "domain": "test", "metadata": "", "gateway_response": "Approved", "message": None,
        "channel": "card", "fees": 2250, "authorization": _authorization(),
        "customer": {"id": 181873746, "email": EMAIL, "customer_code": CUSTOMER_CODE}, "id": 4099260600, **extra,
    }


def _paused(reference):
    """A challenged card: Paystack pauses the charge for the customer to authorize."""
    return {
        "paused": True, "authorization_url": CHALLENGE_URL, "reference": reference,
        "access_code": "0744ub5w7odhhlm", "status": "success",
    }


def _paystack_error(status, message, code=None):
    body = {"status": False, "message": message}
    if code:
        body["code"] = code
    return KirakException(
        f"PAYSTACK gateway returned {status}", code="PAYSTACK_ERROR", status_code=400,
        details={"status": status, "body": body},
    )


def _event_params(event, data):
    body = json.dumps({"event": event, "data": data}).encode("utf-8")
    signature = hmac.new(SECRET.encode("utf-8"), body, hashlib.sha512).hexdigest()
    return {"service": "main", "payload": body, "signature": signature, "headers": {"x-paystack-signature": signature}}


def _charge_success(reference=REFERENCE, amount=1050, **extra):
    return {
        "id": 302961, "status": "success", "reference": reference, "amount": amount, "currency": "NGN",
        "metadata": 0, "customer": {"id": 181873746, "email": EMAIL, "customer_code": CUSTOMER_CODE},
        "authorization": {"authorization_code": AUTH_CODE, "last4": "4081", "brand": "visa"}, "plan": {}, **extra,
    }


def _event(result):
    if result["data"].get("already_processed"):
        return None
    return neutral_event(PaystackProvider.EVENT_MAP.get(result["data"]["event_type"]))


def _module(fake_crud, provider):
    from kirak.core.manifest import PaymentsManifest
    from kirak.payments.payments import Payments

    manifest = PaymentsManifest(require_auth=True)
    module = Payments(kirak_instance=SimpleNamespace(manifest=SimpleNamespace(payments=manifest)))
    module._kirak = fake_crud
    module._get_provider = lambda name=None: provider
    return module


class TestCapabilities:
    def test_saved_methods_and_off_session_are_reported(self, fake_crud):
        caps = _provider(fake_crud).capabilities
        assert {"payment_methods", "off_session"} <= caps
        assert not {"payment_method_setup", "payment_method_attach"} & caps

    def test_saves_during_payment(self):
        assert PaystackProvider.SAVES_DURING_PAYMENT is True

    async def test_setup_without_paying_and_token_attach_are_not_supported(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        for call in (provider.start_payment_method_setup, provider.attach_payment_method):
            with pytest.raises(KirakException) as ei:
                await call({"user_id": "42", "consent": CONSENT, "payment_method_token": "x"})
            assert (ei.value.code, ei.value.status_code) == ("NOT_SUPPORTED", 501)
        assert calls == []


class TestSaveDuringPayment:
    async def test_the_flag_is_kept_on_the_row_with_the_consent(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {("POST", "/transaction/initialize"): {"authorization_url": "https://x"}})

        await provider.initiate_payment({
            "user_id": "42", "amount": 1050, "currency": "NGN", "name": "Pro", "type": "one_time",
            "payment_email": EMAIL, "save_payment_method": True, "consent": CONSENT, "payment_meta": {"order": "A1"},
        })

        [row] = fake_crud.rows("transactions")
        assert row["payment_meta"] == {"order": "A1", "save_payment_method": True, "consent": CONSENT}
        assert "save_payment_method" not in json.dumps(calls[0].json)

    async def test_a_subscription_cannot_save_a_card(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.initiate_payment({
                "user_id": "42", "amount": 50000, "currency": "NGN", "name": "Monthly", "type": "subscription",
                "payment_email": EMAIL, "subscription_plan_id": "PLN_1", "save_payment_method": True,
                "consent": CONSENT,
            })

        assert (ei.value.code, ei.value.status_code) == ("NOT_SUPPORTED", 501)
        assert calls == []
        assert fake_crud.rows("transactions") == []

    async def test_a_verified_reusable_card_is_saved(self, fake_crud):
        provider = _provider(fake_crud)
        _saving_row(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified()})

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert _event(result) == "payment_completed"
        [method] = fake_crud.rows("payment_methods")
        assert method["gateway_method_id"] == AUTH_CODE
        assert method["gateway_customer_id"] == CUSTOMER_CODE
        assert (method["method_type"], method["brand"], method["last4"]) == ("card", "visa", "4081")
        assert (method["exp_month"], method["exp_year"]) == (12, 2030)
        assert method["consent"] == CONSENT
        assert method["meta"] == {"signature": SIGNATURE, "email": EMAIL}
        assert method["status"] == "active" and method["is_default"] is True
        assert (method["user_id"], method["payment_service"]) == ("42", "main")
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_the_card_is_saved_before_the_claim(self, fake_crud):
        provider = _provider(fake_crud)
        row = _saving_row(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified()})
        original = provider.claim_completion
        seen = []

        async def claim(tid, data):
            seen.append(len(fake_crud.rows("payment_methods")))
            return await original(tid, data)

        provider.claim_completion = claim

        await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert seen == [1]
        assert row["payment_status"] == "completed"

    async def test_a_failed_save_fails_the_webhook_before_the_claim(self, fake_crud):
        provider = _provider(fake_crud)
        _saving_row(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified()})
        original = fake_crud.create

        async def create(model, data, **options):
            payload = {"data": data, **options}
            if model == "payment_methods":
                raise RuntimeError("database down")
            return await original(model, payload)

        fake_crud.create = create

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert ei.value.code == "WEBHOOK_EVENT_PROCESSING_FAILED"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    async def test_a_code_saved_for_another_user_is_left_alone(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_method(
            fake_crud, "main", "7", AUTH_CODE, consent={"text_version": "other"},
            meta={"signature": SIGNATURE, "email": "other@example.com"},
        )
        await method_store.save_method(fake_crud, "main", "7", "AUTH_other_older", meta={"signature": SIGNATURE})
        before = [dict(method) for method in fake_crud.rows("payment_methods")]
        _saving_row(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified()})

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert _event(result) == "payment_completed"
        assert fake_crud.rows("payment_methods") == before
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_a_card_that_is_not_reusable_is_not_saved(self, fake_crud):
        provider = _provider(fake_crud)
        _saving_row(fake_crud)
        _gateway(provider, {
            ("GET", f"/transaction/verify/{REFERENCE}"): _verified(authorization=_authorization(reusable=False)),
        })

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert _event(result) == "payment_completed"
        assert fake_crud.rows("payment_methods") == []

    async def test_a_row_without_the_flag_saves_nothing(self, fake_crud):
        provider = _provider(fake_crud)
        _saving_row(fake_crud, payment_meta={})
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified()})

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert _event(result) == "payment_completed"
        assert fake_crud.rows("payment_methods") == []

    async def test_the_newest_authorization_of_a_saved_card_replaces_the_older_one(self, fake_crud):
        """Paystack can issue a new authorization_code per charge; the signature is the card.
        The newest code is kept and takes over the default; the older one is revoked here
        only, never deactivated at Paystack."""
        provider = _provider(fake_crud)
        _method(fake_crud, code="AUTH_first")
        _saving_row(fake_crud)
        calls = _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified()})

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert _event(result) == "payment_completed"
        methods = {m["gateway_method_id"]: m for m in fake_crud.rows("payment_methods")}
        assert (methods["AUTH_first"]["status"], methods["AUTH_first"]["is_default"]) == ("revoked", False)
        assert (methods[AUTH_CODE]["status"], methods[AUTH_CODE]["is_default"]) == ("active", True)
        assert [c.path for c in calls] == [f"/transaction/verify/{REFERENCE}"]

    async def test_the_default_moves_before_the_older_code_is_revoked(self, fake_crud, monkeypatch):
        """Revoking the default first would promote the user's newest other card (here
        another card) for a moment; the new code must already be the default then."""
        provider = _provider(fake_crud)
        _method(fake_crud, code="AUTH_first")
        other = _method(fake_crud, code="AUTH_other_card", signature="SIG_other")
        other["is_default"] = False
        _saving_row(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified()})
        original = method_store.revoke_method
        defaults_at_revoke = []

        async def revoke(crud, service, gateway_method_id):
            defaults_at_revoke.append(
                sorted(m["gateway_method_id"] for m in fake_crud.rows("payment_methods") if m.get("is_default"))
            )
            return await original(crud, service, gateway_method_id)

        monkeypatch.setattr(method_store, "revoke_method", revoke)

        await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert defaults_at_revoke == [[AUTH_CODE]]
        methods = {m["gateway_method_id"]: m for m in fake_crud.rows("payment_methods")}
        assert [c for c, m in methods.items() if m.get("is_default")] == [AUTH_CODE]
        assert methods["AUTH_first"]["status"] == "revoked"

    async def test_a_replaced_card_that_was_not_the_default_leaves_the_default_alone(self, fake_crud):
        provider = _provider(fake_crud)
        _method(fake_crud, code="AUTH_other_card", signature="SIG_other")
        older = _method(fake_crud, code="AUTH_first")
        older["is_default"] = False
        _saving_row(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified()})

        await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        methods = {m["gateway_method_id"]: m for m in fake_crud.rows("payment_methods")}
        assert methods["AUTH_other_card"]["is_default"] is True
        assert methods["AUTH_first"]["status"] == "revoked"
        assert (methods[AUTH_CODE]["status"], methods[AUTH_CODE]["is_default"]) == ("active", False)

    async def test_the_same_card_saved_on_another_instance_is_left_alone(self, fake_crud):
        provider = _provider(fake_crud)
        _method(fake_crud, service="other", code="AUTH_first")
        _saving_row(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified()})

        await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        methods = {m["method_key"]: m for m in fake_crud.rows("payment_methods")}
        assert methods["other:AUTH_first"]["status"] == "active"
        assert methods[f"main:{AUTH_CODE}"]["status"] == "active"

    async def test_a_settled_row_is_not_saved_again(self, fake_crud):
        """A late redelivery must not bring back a card removed since."""
        provider = _provider(fake_crud)
        _saving_row(fake_crud, payment_status="completed")
        _method(fake_crud, status="revoked")
        calls = _gateway(provider, {})

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert result["data"]["already_processed"] is True
        assert calls == []
        assert fake_crud.rows("payment_methods")[0]["status"] == "revoked"

    async def test_an_unconfirmed_charge_saves_nothing(self, fake_crud):
        provider = _provider(fake_crud)
        _saving_row(fake_crud)
        _gateway(provider, {("GET", f"/transaction/verify/{REFERENCE}"): _verified(amount=1)})

        await provider.handle_webhook(_event_params("charge.success", _charge_success()))

        assert fake_crud.rows("payment_methods") == []


class TestDetachAndDefault:
    async def test_detach_deactivates_the_authorization(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {DEACTIVATE: None})

        result = await provider.detach_payment_method({"method": _method(fake_crud)})

        assert result["data"] == {}
        [call] = calls
        assert (call.method, call.path, call.json) == (*DEACTIVATE, {"authorization_code": AUTH_CODE})
        assert call.allow_no_data is True

    async def test_an_authorization_paystack_no_longer_knows_is_detached(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {DEACTIVATE: _paystack_error(404, "Authorization code not found.")})

        result = await provider.detach_payment_method({"method": _method(fake_crud)})

        assert result["data"] == {}

    async def test_another_refusal_raises(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {DEACTIVATE: _paystack_error(401, "Invalid key")})

        with pytest.raises(KirakException) as ei:
            await provider.detach_payment_method({"method": _method(fake_crud)})

        assert ei.value.code == "PAYSTACK_ERROR"

    async def test_an_unknown_outcome_raises(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {DEACTIVATE: GatewayUnavailable("PAYSTACK", "timed out")})

        with pytest.raises(GatewayUnavailable):
            await provider.detach_payment_method({"method": _method(fake_crud)})

    async def test_detach_through_the_operation_revokes_the_row(self, fake_crud):
        from kirak.payments.operations.payment_methods import _detach_payment_method

        provider = _provider(fake_crud)
        _gateway(provider, {DEACTIVATE: _paystack_error(404, "Authorization code not found.")})
        method = _method(fake_crud)

        await _detach_payment_method(_module(fake_crud, provider), "payments", {"payment_method_id": method["id"]}, ADMIN)

        assert fake_crud.rows("payment_methods")[0]["status"] == "revoked"

    @pytest.mark.parametrize("status", ["active", "past_due", "unpaid", "ATTENTION"])
    async def test_a_card_a_running_subscription_started_on_is_removed_only_locally(self, fake_crud, status):
        """Paystack may renew the subscription on the same authorization_code. A status
        Kirak does not know is treated as not ended."""
        from kirak.payments.operations.payment_methods import _detach_payment_method

        provider = _provider(fake_crud)
        _subscribed(fake_crud, status)
        calls = _gateway(provider, {})
        method = _method(fake_crud)

        await _detach_payment_method(_module(fake_crud, provider), "payments", {"payment_method_id": method["id"]}, ADMIN)

        assert calls == []
        assert fake_crud.rows("payment_methods")[0]["status"] == "revoked"
        assert any("renews a subscription" in str(c) for c in provider.logger.info.call_args_list)

    @pytest.mark.parametrize("status", ["canceled"])
    async def test_a_card_of_an_ended_subscription_is_deactivated(self, fake_crud, status):
        provider = _provider(fake_crud)
        _subscribed(fake_crud, status)
        calls = _gateway(provider, {DEACTIVATE: None})

        await provider.detach_payment_method({"method": _method(fake_crud)})

        assert [c.path for c in calls] == [DEACTIVATE[1]]

    @pytest.mark.parametrize("subscribed", [
        {"authorization_code": "AUTH_other"},
        {"service": "other"},
    ])
    async def test_a_subscription_on_another_card_or_instance_does_not_block(self, fake_crud, subscribed):
        provider = _provider(fake_crud)
        _subscribed(fake_crud, "active", **subscribed)
        calls = _gateway(provider, {DEACTIVATE: None})

        await provider.detach_payment_method({"method": _method(fake_crud)})

        assert [c.path for c in calls] == [DEACTIVATE[1]]

    async def test_set_default_is_local_only(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        result = await provider.set_default_payment_method({"method": _method(fake_crud)})

        assert result["data"] == {}
        assert calls == []


class TestCharge:
    async def test_charges_the_authorization_after_saving_the_row_with_its_reference(self, fake_crud):
        provider = _provider(fake_crud)
        seen = []

        async def fake(method, path, *, json=None, allow_no_data=False):
            seen.append(([dict(r) for r in fake_crud.rows("transactions")], method, path, json))
            return _charged(json["reference"])

        provider._paystack_http = AsyncMock(side_effect=fake)

        await provider.charge_off_session(_charge_params(fake_crud))

        [(rows, method, path, body)] = seen
        [row] = rows
        reference = row["transaction_id"]
        assert re.fullmatch(r"kirak-[0-9a-f]{32}", reference)
        assert (row["payment_status"], row["idempotency_key"]) == ("pending", "k1")
        assert (method, path) == CHARGE
        assert {k: v for k, v in body.items() if k != "metadata"} == {
            "authorization_code": AUTH_CODE, "email": EMAIL, "amount": 150000, "currency": "NGN",
            "reference": reference,
        }
        assert json.loads(body["metadata"]) == {"kirak_transaction_id": str(row["id"]), "kirak_instance": "main"}

    async def test_two_databases_with_the_same_user_and_key_get_different_references(self, fake_crud):
        """A derived reference would let one database's row take another's charge."""
        other_crud = FakeCrud()
        references = []
        for crud in (fake_crud, other_crud):
            provider = _provider(crud)
            calls = _gateway(provider, {CHARGE: _echo()})
            await provider.charge_off_session(_charge_params(crud))
            references.append(calls[0].json["reference"])

        assert references[0] != references[1]
        assert "k1" not in references[0]
        assert hashlib.sha256(b"off_session:42:k1").hexdigest()[:32] not in references[0]

    async def test_an_echoed_reference_that_differs_is_logged(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGE: _charged("kirak-somethingelse")})

        await provider.charge_off_session(_charge_params(fake_crud))

        assert any("kirak-somethingelse" in str(c) for c in provider.logger.warning.call_args_list)

    async def test_xof_is_sent_in_subunits(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {CHARGE: _echo()})

        await provider.charge_off_session(_charge_params(fake_crud, amount=1500, currency="xof"))

        assert (calls[0].json["amount"], calls[0].json["currency"]) == (150000, "XOF")

    async def test_a_success_leaves_completion_to_the_webhook(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGE: _echo()})

        result = await provider.charge_off_session(_charge_params(fake_crud))

        [row] = fake_crud.rows("transactions")
        reference = _reference(fake_crud)
        assert result["data"] == {"transaction_id": row["id"], "status": "processing", "gateway_payment_id": reference}
        assert row["payment_status"] == "processing"
        assert not any("answered for reference" in str(c) for c in provider.logger.warning.call_args_list)
        assert row["ipn_dump"]["paystack_transaction_id"] == 4099260600
        assert row["ipn_dump"]["status"] == "success"

    async def test_a_paused_charge_requires_action_at_paystacks_url(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGE: _paused_echo})

        result = await provider.charge_off_session(_charge_params(fake_crud))

        assert result["data"]["status"] == "requires_action"
        assert result["data"]["action_url"] == CHALLENGE_URL
        assert result["data"]["gateway_payment_id"] == _reference(fake_crud)
        assert "decline_code" not in result["data"]
        assert fake_crud.rows("transactions")[0]["payment_status"] == "requires_action"

    @pytest.mark.parametrize("status", ["pending", "queued", "ongoing"])
    async def test_a_charge_in_progress_is_processing(self, fake_crud, status):
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGE: _echo(status=status)})

        result = await provider.charge_off_session(_charge_params(fake_crud))

        assert result["data"]["status"] == "processing"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "processing"

    async def test_a_failed_charge_is_failed_with_the_gateway_response(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGE: _echo(status="failed", gateway_response="Insufficient Funds")})

        result = await provider.charge_off_session(_charge_params(fake_crud))

        assert result["data"]["status"] == "failed"
        assert result["data"]["decline_code"] == "Insufficient Funds"
        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "failed"
        assert _replay(row)["data"]["decline_code"] == "Insufficient Funds"

    async def test_a_400_decline_is_failed_with_the_message(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGE: _paystack_error(400, "Declined")})

        result = await provider.charge_off_session(_charge_params(fake_crud))

        assert result["data"]["status"] == "failed"
        assert result["data"]["decline_code"] == "Declined"
        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "failed"
        assert row["ipn_dump"]["error_status"] == 400

    async def test_another_4xx_is_failed_and_raises(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGE: _paystack_error(401, "Invalid key")})

        with pytest.raises(KirakException) as ei:
            await provider.charge_off_session(_charge_params(fake_crud))

        assert ei.value.code == "PAYSTACK_ERROR"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "failed"

    @pytest.mark.parametrize("error", [
        GatewayUnavailable("PAYSTACK", "PAYSTACK request timed out"),
        GatewayUnavailable("PAYSTACK", "PAYSTACK gateway returned 503", details={"status": 503}),
        GatewayUnavailable("PAYSTACK", "PAYSTACK gateway returned 429", details={"status": 429}),
        GatewayUnavailable("PAYSTACK", "PAYSTACK returned a response without data"),
        _paystack_error(400, "Duplicate Transaction Reference", code="duplicate_reference"),
    ])
    async def test_an_unknown_outcome_is_processing_never_failed(self, fake_crud, error):
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGE: error})

        result = await provider.charge_off_session(_charge_params(fake_crud))

        reference = _reference(fake_crud)
        assert result["data"] == {"transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "status": "processing", "gateway_payment_id": reference}
        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "processing"
        assert row["ipn_dump"]["outcome"] == "unknown"
        assert _replay(row)["data"]["gateway_payment_id"] == reference

    async def test_a_card_saved_without_an_email_charges_nothing(self, fake_crud):
        provider = _provider(fake_crud)
        _method(fake_crud, email=None)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.charge_off_session(_charge_params(fake_crud))

        assert (ei.value.code, ei.value.status_code) == ("MISSING_PAYMENT_EMAIL", 400)
        assert calls == []
        assert fake_crud.rows("transactions") == []


class TestChargeOperation:
    """Through the charge_off_session operation, as a caller uses it."""

    async def test_the_same_key_is_replayed_without_a_second_charge(self, fake_crud):
        provider = _provider(fake_crud)
        method, _ = await method_store.save_method(
            fake_crud, "main", "42", AUTH_CODE, gateway_customer_id=CUSTOMER_CODE, meta={"email": EMAIL},
        )
        calls = _gateway(provider, {CHARGE: _echo()})
        module = _module(fake_crud, provider)
        params = {"user_id": "42", "amount": 150000, "currency": "NGN", "name": "Usage", "idempotency_key": "k1"}

        first = await _charge_off_session(module, "payments", dict(params), ADMIN)
        second = await _charge_off_session(module, "payments", dict(params), ADMIN)

        assert len(calls) == 1
        assert second["data"]["transaction_id"] == first["data"]["transaction_id"]
        assert second["data"]["gateway_payment_id"] == first["data"]["gateway_payment_id"] == _reference(fake_crud)

    async def test_requires_action_returns_and_replays_paystacks_url(self, fake_crud):
        provider = _provider(fake_crud)
        await method_store.save_method(
            fake_crud, "main", "42", AUTH_CODE, gateway_customer_id=CUSTOMER_CODE, meta={"email": EMAIL},
        )
        calls = _gateway(provider, {CHARGE: _paused_echo})
        module = _module(fake_crud, provider)
        params = {"user_id": "42", "amount": 150000, "currency": "NGN", "name": "Usage", "idempotency_key": "k1"}

        first = await _charge_off_session(module, "payments", dict(params), ADMIN)
        second = await _charge_off_session(module, "payments", dict(params), ADMIN)

        assert [c.path for c in calls] == ["/transaction/charge_authorization"]
        assert first["data"]["action_url"] == second["data"]["action_url"] == CHALLENGE_URL
        assert len(fake_crud.rows("transactions")) == 1


class TestChargeWebhooks:
    async def test_charge_success_completes_the_off_session_row_once(self, fake_crud):
        provider = _provider(fake_crud)
        routes = {CHARGE: _echo()}
        _gateway(provider, routes)
        charged = await provider.charge_off_session(_charge_params(fake_crud))
        reference = _reference(fake_crud)
        routes[("GET", f"/transaction/verify/{reference}")] = _verified(
            reference=reference, amount=150000, metadata=json.dumps({"kirak_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "kirak_instance": "main"}),
        )

        first = await provider.handle_webhook(_event_params("charge.success", _charge_success(reference, 150000)))
        # A retry whose bytes differ gets past the body-hash dedup; the row stops it.
        second = await provider.handle_webhook(
            _event_params("charge.success", _charge_success(reference, 150000, message="retry")),
        )

        assert _event(first) == "payment_completed"
        assert (first["data"]["transaction_id"], first["data"]["amount"]) == (charged["data"]["transaction_id"], 150000)
        assert second["data"]["already_processed"] is True
        [row] = fake_crud.rows("transactions")
        assert (row["payment_status"], row["transaction_id"]) == ("completed", reference)
        assert fake_crud.rows("payment_methods")[0]["gateway_method_id"] == AUTH_CODE
        assert len(fake_crud.rows("payment_methods")) == 1

    async def test_charge_success_before_the_response_is_not_downgraded(self, fake_crud):
        provider = _provider(fake_crud)
        routes = {}
        _gateway(provider, routes)
        verify_only = provider._paystack_http

        async def fake(method, path, *, json=None, allow_no_data=False):
            if (method, path) == CHARGE:
                reference = json["reference"]
                routes[("GET", f"/transaction/verify/{reference}")] = _verified(reference=reference, amount=150000)
                await provider.handle_webhook(_event_params("charge.success", _charge_success(reference, 150000)))
                return _charged(reference)
            return await verify_only(method, path, json=json, allow_no_data=allow_no_data)

        provider._paystack_http = AsyncMock(side_effect=fake)

        result = await provider.charge_off_session(_charge_params(fake_crud))

        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "completed"
        assert result["data"]["status"] == "completed"

    async def test_a_charge_authorized_after_a_challenge_completes(self, fake_crud):
        provider = _provider(fake_crud)
        routes = {CHARGE: _paused_echo}
        _gateway(provider, routes)
        await provider.charge_off_session(_charge_params(fake_crud))
        reference = _reference(fake_crud)
        routes[("GET", f"/transaction/verify/{reference}")] = _verified(reference=reference, amount=150000)

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success(reference, 150000)))

        assert _event(result) == "payment_completed"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_an_unknown_outcome_later_found_failed_by_verify_is_failed(self, fake_crud):
        """Paystack sends no webhook for a failed charge; verify_payment settles it."""
        provider = _provider(fake_crud)
        routes = {CHARGE: GatewayUnavailable("PAYSTACK", "timed out")}
        _gateway(provider, routes)
        await provider.charge_off_session(_charge_params(fake_crud))
        reference = _reference(fake_crud)
        routes[("GET", f"/transaction/verify/{reference}")] = _verified(
            reference=reference, amount=150000, status="failed",
        )

        result = await provider.verify_payment({"payment_id": reference})

        assert result["data"]["status"] == "failed"

    @pytest.mark.parametrize("metadata", [
        {"kirak_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "kirak_instance": "other"},
        json.dumps({"kirak_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0063", "kirak_instance": "main"}),
    ])
    async def test_verify_metadata_naming_another_row_or_instance_is_not_confirmed(self, fake_crud, metadata):
        provider = _provider(fake_crud)
        routes = {CHARGE: _echo()}
        _gateway(provider, routes)
        await provider.charge_off_session(_charge_params(fake_crud))
        reference = _reference(fake_crud)
        routes[("GET", f"/transaction/verify/{reference}")] = _verified(
            reference=reference, amount=150000, metadata=metadata,
        )

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success(reference, 150000)))

        assert result["data"]["event_type"] == "charge.success.unconfirmed"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "processing"

    async def test_an_off_session_row_of_another_instance_is_foreign(self, fake_crud):
        other = _provider(fake_crud, name="other")
        _method(fake_crud, service="other")
        _gateway(other, {CHARGE: _echo()})
        await other.charge_off_session(_charge_params(fake_crud))
        reference = _reference(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        result = await provider.handle_webhook(_event_params("charge.success", _charge_success(reference, 150000)))

        assert result["data"]["already_processed"] is True
        assert calls == []
        assert fake_crud.rows("transactions")[0]["payment_status"] == "processing"

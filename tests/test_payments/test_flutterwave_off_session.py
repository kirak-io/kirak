# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Flutterwave saved cards (card tokens) and charge_off_session
(POST /v3/tokenized-charges). Only the _flutterwave_http seam is mocked.

Facts from Flutterwave's docs: the token is data.card.token on verify (never in the webhook), is
valid for one year and only with the email of the first charge; a tokenized charge
needs token, email, currency, country, amount, tx_ref and redirect_url; 3DS is the
default (HTTP 200, status pending, data.meta.authorization.redirect), NOAUTH answers
successful; a wrong token or email is a 400; there is no token delete API and no
setup-only save. Responses follow the docs/tokenization and
docs/transaction-verification samples.
"""
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.payments.operations.payment_methods import _charge_off_session, _replay
from kirak.payments.operations.webhook import neutral_event
from kirak.payments.services.flutterwave import FlutterwaveProvider
from kirak.payments.utils import method_store
from kirak.core.http import GatewayUnavailable
from tests.test_payments.conftest import FakeCrud, fake_http, fake_id

SECRET = "FLWSECK_TEST-kirakfixturesecret-X"
SECRET_HASH = "kirak-fixture-secret-hash"
TX_REF = "kirak-0123456789abcdef0123456789abcdef"
TX_ID = 1163068
CHARGE_ID = 1163099
EMAIL = "buyer@example.com"
TOKEN = "flw-t1nf-f9b3bf384cd30d6fca42b6df9d27bd2f-m03k"
CONSENT = {"text_version": "v1", "agreed_at": "2026-09-24T00:00:00+00:00", "ip": "1.2.3.4"}
CHARGE = ("POST", "/tokenized-charges")
VERIFY = ("GET", f"/transactions/{TX_ID}/verify")
CHALLENGE_URL = "https://ravesandboxapi.flutterwave.com/mockvbvpage?ref=FLW-MOCK-5c2e2d59&code=00&message=Approved"
SUCCESS_URL = "https://shop.example/ok"
ADMIN = {"role": "admin", "user_id": "1"}
IDENTITY = "553188-2950-09/32"
# The verified charge's created_at: the token is valid for one year from it.
CHARGED_AT = datetime.now(timezone.utc) - timedelta(days=30)


def _provider(fake_crud, name="main", **overrides):
    config = {
        "name": name, "secret_key": SECRET, "secret_hash": SECRET_HASH, "success_url": SUCCESS_URL, "country": "NG",
        **overrides,
    }
    return FlutterwaveProvider(config=config, payments=SimpleNamespace(_kirak=fake_crud, logger=MagicMock()))


def _gateway(provider, routes):
    return fake_http(provider, "_flutterwave_http", routes)


def _card(**overrides):
    """The card object of the docs/transaction-verification sample (verify only)."""
    return {
        "first_6digits": "553188", "last_4digits": "2950", "issuer": "MASTERCARD  CREDIT", "country": "NG",
        "type": "MASTERCARD", "token": TOKEN, "expiry": "09/32", **overrides,
    }


def _verified(tx_id=TX_ID, tx_ref=TX_REF, amount=3000, status="successful", card=None, **extra):
    return {
        "id": tx_id, "tx_ref": tx_ref, "flw_ref": "FLW-M03K-02c21a8095c7e064b8b9714db834080b", "amount": amount,
        "currency": "NGN", "charged_amount": amount, "app_fee": 42, "merchant_fee": 0,
        "processor_response": "Approved", "auth_model": "PIN", "status": status, "payment_type": "card",
        "created_at": CHARGED_AT.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "account_id": 73362, "meta": None,
        "customer": {"id": 252759, "name": "Yemi Desola", "email": EMAIL},
        "card": _card() if card is None else card, **extra,
    }


def _saving_row(fake_crud, **fields):
    """A one-time checkout row whose buyer asked to save the card."""
    data = {
        "user_id": "42", "payment_status": "pending", "transaction_id": TX_REF, "amount": 300000, "quantity": 1,
        "net_amount": 300000, "currency": "NGN", "payment_service": "main", "payment_email": EMAIL,
        "transaction_type": "one_time", "payment_meta": {"save_payment_method": True, "consent": CONSENT},
        "ipn_dump": {}, **fields,
    }
    fake_crud._ids["transactions"] = fake_crud._ids.get("transactions", 0) + 1
    data["id"] = fake_id(fake_crud._ids["transactions"])
    fake_crud.rows("transactions").append(data)
    return data


def _method(fake_crud, service="main", token=TOKEN, identity=IDENTITY, status="active", email=EMAIL, **fields):
    expires = (datetime.now(timezone.utc) + timedelta(days=300)).isoformat()
    row = {
        "method_key": f"{service}:{token}", "user_id": "42", "payment_service": service, "gateway_method_id": token,
        "gateway_customer_id": "252759", "method_type": "card", "brand": "MASTERCARD", "last4": "2950",
        "exp_month": 9, "exp_year": 2032, "status": status, "is_default": status == "active",
        "meta": {"email": email, "card_identity": identity, "token_expires_at": expires}, **fields,
    }
    fake_crud._ids["payment_methods"] = fake_crud._ids.get("payment_methods", 0) + 1
    row["id"] = fake_id(fake_crud._ids["payment_methods"])
    fake_crud.rows("payment_methods").append(row)
    return row


def _charge_params(fake_crud, **overrides):
    methods = fake_crud.rows("payment_methods")
    method = methods[0] if methods else _method(fake_crud)
    return {
        "user_id": "42", "amount": 150000, "currency": "NGN", "name": "Usage", "idempotency_key": "k1",
        "initiated_by": {"role": "system", "user_id": None}, "method": dict(method), **overrides,
    }


def _charged(tx_ref, status="successful", **extra):
    """A POST /v3/tokenized-charges answer (data); NOAUTH: "Charge successful"."""
    return {
        "id": CHARGE_ID, "tx_ref": tx_ref, "flw_ref": "FLW-M03K-a5c8c9f7f4b1", "amount": 1500, "currency": "NGN",
        "charged_amount": 1500, "app_fee": 21, "merchant_fee": 0, "processor_response": "Approved",
        "auth_model": "noauth", "status": status, "payment_type": "card", "card": _card(),
        "customer": {"id": 252759, "email": EMAIL}, **extra,
    }


def _challenged(tx_ref):
    """3DS, the default: "Charge initiated", pending, with the redirect to authorize it."""
    return _charged(
        tx_ref, status="pending", auth_model="VBVSECURECODE", processor_response="Pending Validation",
        meta={"authorization": {"mode": "redirect", "redirect": CHALLENGE_URL}},
    )


def _echo(**extra):
    return lambda body: _charged(body["tx_ref"], **extra)


def _challenged_echo(body):
    return _challenged(body["tx_ref"])


def _tx_ref(fake_crud):
    """The tx_ref charge_off_session stored on its (only) off-session row."""
    [row] = [r for r in fake_crud.rows("transactions") if r.get("transaction_type") == "off_session"]
    return row["transaction_id"]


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
    """The docs/webhooks charge.completed sample: its card object has no token."""
    card = {k: v for k, v in _card().items() if k != "token"}
    return {"event": "charge.completed", "data": {
        "id": tx_id, "tx_ref": tx_ref, "flw_ref": "PeterEkene/FLW270177170", "amount": amount, "currency": "NGN",
        "charged_amount": amount, "status": status, "payment_type": "card", "card": card,
        "customer": {"id": 215604089, "email": EMAIL}, **extra,
    }}


def _event(result):
    if result["data"].get("already_processed"):
        return None
    return neutral_event(FlutterwaveProvider.EVENT_MAP.get(result["data"]["event_type"]))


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
        assert FlutterwaveProvider.SAVES_DURING_PAYMENT is True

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
        calls = _gateway(provider, {("POST", "/payments"): {"link": "https://checkout.flutterwave.com/x"}})

        await provider.initiate_payment({
            "user_id": "42", "amount": 300000, "currency": "NGN", "name": "Pro", "type": "one_time",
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
                "payment_email": EMAIL, "subscription_plan_id": "3807", "save_payment_method": True,
                "consent": CONSENT,
            })

        assert (ei.value.code, ei.value.status_code) == ("NOT_SUPPORTED", 501)
        assert calls == []
        assert fake_crud.rows("transactions") == []

    async def test_the_token_of_the_verified_charge_is_saved(self, fake_crud):
        """The webhook's card has no token; the re-verify's has."""
        provider = _provider(fake_crud)
        _saving_row(fake_crud)
        _gateway(provider, {VERIFY: _verified()})

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert _event(result) == "payment_completed"
        [method] = fake_crud.rows("payment_methods")
        assert method["gateway_method_id"] == TOKEN
        assert method["gateway_customer_id"] == "252759"
        assert (method["method_type"], method["brand"], method["last4"]) == ("card", "MASTERCARD", "2950")
        assert (method["exp_month"], method["exp_year"]) == (9, 2032)
        assert method["consent"] == CONSENT
        expires = datetime.fromisoformat(method["meta"]["token_expires_at"])
        assert expires == CHARGED_AT.replace(microsecond=0) + timedelta(days=365)
        assert method["meta"] == {
            "email": EMAIL, "card_identity": IDENTITY, "token_expires_at": method["meta"]["token_expires_at"],
        }
        assert method["status"] == "active" and method["is_default"] is True
        assert (method["user_id"], method["payment_service"]) == ("42", "main")
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_the_charges_email_is_kept_over_the_rows(self, fake_crud):
        """Only the email of the first charge can charge the token."""
        provider = _provider(fake_crud)
        _saving_row(fake_crud, payment_email="other@example.com")
        _gateway(provider, {VERIFY: _verified()})

        await provider.handle_webhook(_event_params(_charge_completed()))

        assert fake_crud.rows("payment_methods")[0]["meta"]["email"] == EMAIL

    async def test_the_card_is_saved_before_the_claim(self, fake_crud):
        provider = _provider(fake_crud)
        row = _saving_row(fake_crud)
        _gateway(provider, {VERIFY: _verified()})
        original = provider.claim_completion
        seen = []

        async def claim(tid, data):
            seen.append(len(fake_crud.rows("payment_methods")))
            return await original(tid, data)

        provider.claim_completion = claim

        await provider.handle_webhook(_event_params(_charge_completed()))

        assert seen == [1]
        assert row["payment_status"] == "completed"

    async def test_a_failed_save_fails_the_webhook_before_the_claim(self, fake_crud):
        provider = _provider(fake_crud)
        _saving_row(fake_crud)
        _gateway(provider, {VERIFY: _verified()})
        original = fake_crud.create

        async def create(model, data, **options):
            payload = {"data": data, **options}
            if model == "payment_methods":
                raise RuntimeError("database down")
            return await original(model, payload)

        fake_crud.create = create

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_event_params(_charge_completed()))

        assert ei.value.code == "WEBHOOK_EVENT_PROCESSING_FAILED"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"

    @pytest.mark.parametrize("card", [{}, _card(token=None)])
    async def test_a_payment_without_a_card_token_saves_nothing(self, fake_crud, card):
        """Only cards are tokenized (a mobile money payment has no card)."""
        provider = _provider(fake_crud)
        _saving_row(fake_crud)
        _gateway(provider, {VERIFY: _verified(card=card, payment_type="mobilemoneyug")})

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert _event(result) == "payment_completed"
        assert fake_crud.rows("payment_methods") == []

    async def test_an_unreadable_expiry_or_time_is_saved_without_it(self, fake_crud):
        provider = _provider(fake_crud)
        _saving_row(fake_crud)
        _gateway(provider, {VERIFY: _verified(card=_card(expiry="soon"), created_at="yesterday")})

        await provider.handle_webhook(_event_params(_charge_completed()))

        [method] = fake_crud.rows("payment_methods")
        assert (method["exp_month"], method["exp_year"]) == (None, None)
        assert method["meta"] == {"email": EMAIL}

    async def test_a_row_without_the_flag_saves_nothing(self, fake_crud):
        provider = _provider(fake_crud)
        _saving_row(fake_crud, payment_meta={})
        _gateway(provider, {VERIFY: _verified()})

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert _event(result) == "payment_completed"
        assert fake_crud.rows("payment_methods") == []

    async def test_the_newest_token_of_a_saved_card_replaces_the_older_one(self, fake_crud):
        """Same first 6, last 4 and expiry: the same card. The newest token (valid a
        year from now) is kept; the older one is revoked here only (no API to delete it)."""
        provider = _provider(fake_crud)
        _method(fake_crud, token="flw-t1nf-older", email="old@example.com")
        _saving_row(fake_crud)
        calls = _gateway(provider, {VERIFY: _verified()})

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert _event(result) == "payment_completed"
        methods = {m["gateway_method_id"]: m for m in fake_crud.rows("payment_methods")}
        assert (methods["flw-t1nf-older"]["status"], methods["flw-t1nf-older"]["is_default"]) == ("revoked", False)
        assert (methods[TOKEN]["status"], methods[TOKEN]["is_default"]) == ("active", True)
        assert [c.path for c in calls] == [VERIFY[1]]

    async def test_the_default_moves_before_the_older_token_is_revoked(self, fake_crud, monkeypatch):
        provider = _provider(fake_crud)
        _method(fake_crud, token="flw-t1nf-older")
        other = _method(fake_crud, token="flw-t1nf-other-card", identity="411111-1111-01/30")
        other["is_default"] = False
        _saving_row(fake_crud)
        _gateway(provider, {VERIFY: _verified()})
        original = method_store.revoke_method
        defaults_at_revoke = []

        async def revoke(crud, service, gateway_method_id):
            defaults_at_revoke.append(
                sorted(m["gateway_method_id"] for m in fake_crud.rows("payment_methods") if m.get("is_default"))
            )
            return await original(crud, service, gateway_method_id)

        monkeypatch.setattr(method_store, "revoke_method", revoke)

        await provider.handle_webhook(_event_params(_charge_completed()))

        assert defaults_at_revoke == [[TOKEN]]
        methods = {m["gateway_method_id"]: m for m in fake_crud.rows("payment_methods")}
        assert [t for t, m in methods.items() if m.get("is_default")] == [TOKEN]
        assert methods["flw-t1nf-older"]["status"] == "revoked"

    async def test_a_replaced_token_that_was_not_the_default_leaves_the_default_alone(self, fake_crud):
        provider = _provider(fake_crud)
        _method(fake_crud, token="flw-t1nf-other-card", identity="411111-1111-01/30")
        older = _method(fake_crud, token="flw-t1nf-older")
        older["is_default"] = False
        _saving_row(fake_crud)
        _gateway(provider, {VERIFY: _verified()})

        await provider.handle_webhook(_event_params(_charge_completed()))

        methods = {m["gateway_method_id"]: m for m in fake_crud.rows("payment_methods")}
        assert methods["flw-t1nf-other-card"]["is_default"] is True
        assert methods["flw-t1nf-older"]["status"] == "revoked"
        assert (methods[TOKEN]["status"], methods[TOKEN]["is_default"]) == ("active", False)

    @pytest.mark.parametrize("method", [
        {"service": "other"},
        {"identity": "553188-2950-09/31"},
        {"identity": "553188-1111-09/32"},
    ])
    async def test_another_card_or_the_same_card_on_another_instance_is_left_alone(self, fake_crud, method):
        provider = _provider(fake_crud)
        _method(fake_crud, token="flw-t1nf-older", **method)
        _saving_row(fake_crud)
        _gateway(provider, {VERIFY: _verified()})

        await provider.handle_webhook(_event_params(_charge_completed()))

        methods = {m["gateway_method_id"]: m for m in fake_crud.rows("payment_methods")}
        assert methods["flw-t1nf-older"]["status"] == "active"
        assert methods[TOKEN]["status"] == "active"

    async def test_a_settled_row_is_not_saved_again(self, fake_crud):
        """A late delivery of another attempt must not bring back a card removed since."""
        provider = _provider(fake_crud)
        _saving_row(fake_crud, payment_status="completed", ipn_dump={"flutterwave_transaction_id": TX_ID})
        _method(fake_crud, status="revoked")
        calls = _gateway(provider, {})

        result = await provider.handle_webhook(_event_params(_charge_completed(tx_id=TX_ID + 1)))

        assert result["data"]["already_processed"] is True
        assert calls == []
        assert fake_crud.rows("payment_methods")[0]["status"] == "revoked"

    async def test_an_unconfirmed_charge_saves_nothing(self, fake_crud):
        provider = _provider(fake_crud)
        _saving_row(fake_crud)
        _gateway(provider, {VERIFY: _verified(amount=1)})

        await provider.handle_webhook(_event_params(_charge_completed()))

        assert fake_crud.rows("payment_methods") == []

    async def test_a_failed_attempt_saves_nothing(self, fake_crud):
        provider = _provider(fake_crud)
        _saving_row(fake_crud)
        _gateway(provider, {VERIFY: _verified(status="failed")})

        await provider.handle_webhook(_event_params(_charge_completed(status="failed")))

        assert fake_crud.rows("payment_methods") == []
        assert fake_crud.rows("transactions")[0]["payment_status"] == "pending"


class TestDetachAndDefault:
    async def test_detach_is_local_only(self, fake_crud):
        """Flutterwave has no API to delete a card token."""
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        result = await provider.detach_payment_method({"method": _method(fake_crud)})

        assert result["data"] == {}
        assert calls == []
        assert any("until it expires" in str(c) for c in provider.logger.info.call_args_list)

    async def test_detach_through_the_operation_revokes_the_row(self, fake_crud):
        from kirak.payments.operations.payment_methods import _detach_payment_method

        provider = _provider(fake_crud)
        calls = _gateway(provider, {})
        method = _method(fake_crud)

        await _detach_payment_method(_module(fake_crud, provider), "payments", {"payment_method_id": method["id"]}, ADMIN)

        assert calls == []
        assert fake_crud.rows("payment_methods")[0]["status"] == "revoked"

    async def test_list_reads_the_saved_cards_without_a_call(self, fake_crud):
        from kirak.payments.operations.payment_methods import _list_payment_methods

        provider = _provider(fake_crud)
        calls = _gateway(provider, {})
        _method(fake_crud)

        result = await _list_payment_methods(_module(fake_crud, provider), "payments", {"user_id": "42"}, ADMIN)

        [listed] = result["data"]["payment_methods"]
        assert (listed["payment_service"], listed["brand"], listed["last4"], listed["is_default"]) == (
            "main", "MASTERCARD", "2950", True,
        )
        assert "meta" not in listed
        assert calls == []

    async def test_set_default_is_local_only(self, fake_crud):
        from kirak.payments.operations.payment_methods import _set_default_payment_method

        provider = _provider(fake_crud)
        calls = _gateway(provider, {})
        _method(fake_crud)
        second = _method(fake_crud, token="flw-t1nf-other-card", identity="411111-1111-01/30")
        second["is_default"] = False

        await _set_default_payment_method(
            _module(fake_crud, provider), "payments", {"payment_method_id": second["id"]}, ADMIN,
        )

        assert calls == []
        assert [m["gateway_method_id"] for m in fake_crud.rows("payment_methods") if m["is_default"]] == [
            "flw-t1nf-other-card",
        ]


class TestCharge:
    async def test_charges_the_token_after_saving_the_row_with_its_tx_ref(self, fake_crud):
        provider = _provider(fake_crud)
        seen = []

        async def fake(method, path, *, json=None, params=None, allow_no_data=False, allow_bare=False, envelope=False):
            seen.append(([dict(r) for r in fake_crud.rows("transactions")], method, path, json))
            return _charged(json["tx_ref"])

        provider._flutterwave_http = AsyncMock(side_effect=fake)

        await provider.charge_off_session(_charge_params(fake_crud))

        [(rows, method, path, body)] = seen
        [row] = rows
        tx_ref = row["transaction_id"]
        assert re.fullmatch(r"kirak-[0-9a-f]{32}", tx_ref)
        assert (row["payment_status"], row["idempotency_key"]) == ("pending", "k1")
        assert (method, path) == CHARGE
        assert body == {
            "token": TOKEN, "email": EMAIL, "amount": "1500.00", "currency": "NGN", "country": "NG",
            "tx_ref": tx_ref, "redirect_url": SUCCESS_URL,
            "meta": {"kirak_transaction_id": str(row["id"]), "kirak_instance": "main"},
        }

    async def test_two_databases_with_the_same_user_and_key_get_different_tx_refs(self, fake_crud):
        """A derived tx_ref would let one database's row take another's charge."""
        other_crud = FakeCrud()
        tx_refs = []
        for crud in (fake_crud, other_crud):
            provider = _provider(crud)
            calls = _gateway(provider, {CHARGE: _echo()})
            await provider.charge_off_session(_charge_params(crud))
            tx_refs.append(calls[0].json["tx_ref"])

        assert tx_refs[0] != tx_refs[1]
        assert "k1" not in tx_refs[0]
        assert hashlib.sha256(b"off_session:42:k1").hexdigest()[:32] not in tx_refs[0]

    async def test_a_zero_decimal_currency_is_sent_in_whole_units(self, fake_crud):
        provider = _provider(fake_crud)
        calls = _gateway(provider, {CHARGE: _echo()})

        await provider.charge_off_session(_charge_params(fake_crud, amount=5000, currency="ugx"))

        assert (calls[0].json["amount"], calls[0].json["currency"]) == ("5000", "UGX")

    async def test_the_country_is_sent_in_upper_case(self, fake_crud):
        provider = _provider(fake_crud, country="ke")
        calls = _gateway(provider, {CHARGE: _echo()})

        await provider.charge_off_session(_charge_params(fake_crud))

        assert calls[0].json["country"] == "KE"

    async def test_a_success_leaves_completion_to_the_webhook(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGE: _echo()})

        result = await provider.charge_off_session(_charge_params(fake_crud))

        [row] = fake_crud.rows("transactions")
        tx_ref = _tx_ref(fake_crud)
        assert result["data"] == {"transaction_id": row["id"], "status": "processing", "gateway_payment_id": tx_ref}
        assert row["payment_status"] == "processing"
        assert (row["ipn_dump"]["flutterwave_transaction_id"], row["ipn_dump"]["status"]) == (CHARGE_ID, "successful")
        assert not any("answered for tx_ref" in str(c) for c in provider.logger.warning.call_args_list)

    async def test_a_3ds_charge_requires_action_at_flutterwaves_url(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGE: _challenged_echo})

        result = await provider.charge_off_session(_charge_params(fake_crud))

        assert result["data"]["status"] == "requires_action"
        assert result["data"]["action_url"] == CHALLENGE_URL
        assert result["data"]["gateway_payment_id"] == _tx_ref(fake_crud)
        assert "decline_code" not in result["data"]
        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "requires_action"
        assert row["ipn_dump"]["flutterwave_transaction_id"] == CHARGE_ID

    @pytest.mark.parametrize("extra", [{"status": "pending"}, {"status": "pending", "meta": {"authorization": {}}}])
    async def test_a_pending_charge_without_a_redirect_is_processing(self, fake_crud, extra):
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGE: _echo(**extra)})

        result = await provider.charge_off_session(_charge_params(fake_crud))

        assert result["data"]["status"] == "processing"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "processing"

    async def test_a_failed_charge_is_failed_with_the_processor_response(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGE: _echo(status="failed", processor_response="Insufficient Funds")})

        result = await provider.charge_off_session(_charge_params(fake_crud))

        assert result["data"]["status"] == "failed"
        assert result["data"]["decline_code"] == "Insufficient Funds"
        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "failed"
        assert _replay(row)["data"]["decline_code"] == "Insufficient Funds"

    async def test_a_400_decline_is_failed_with_the_message(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGE: _flutterwave_error(400, "Wrong token or email passed")})

        result = await provider.charge_off_session(_charge_params(fake_crud))

        assert result["data"]["status"] == "failed"
        assert result["data"]["decline_code"] == "Wrong token or email passed"
        assert result["data"]["gateway_payment_id"] == _tx_ref(fake_crud)
        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "failed"
        assert row["ipn_dump"]["error_status"] == 400

    async def test_another_4xx_is_failed_and_raises(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGE: _flutterwave_error(401, "Authorization required")})

        with pytest.raises(KirakException) as ei:
            await provider.charge_off_session(_charge_params(fake_crud))

        assert ei.value.code == "FLUTTERWAVE_ERROR"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "failed"

    @pytest.mark.parametrize("error", [
        _unavailable(), _unavailable(503), _unavailable(429),
        GatewayUnavailable("FLUTTERWAVE", "FLUTTERWAVE returned a response without data"),
    ])
    async def test_an_unknown_outcome_is_processing_never_failed(self, fake_crud, error):
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGE: error})

        result = await provider.charge_off_session(_charge_params(fake_crud))

        tx_ref = _tx_ref(fake_crud)
        assert result["data"] == {"transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "status": "processing", "gateway_payment_id": tx_ref}
        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "processing"
        assert row["ipn_dump"]["outcome"] == "unknown"
        assert _replay(row)["data"]["gateway_payment_id"] == tx_ref

    async def test_a_reply_that_is_not_an_object_is_an_unknown_outcome(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGE: [[]]})

        result = await provider.charge_off_session(_charge_params(fake_crud))

        assert result["data"]["status"] == "processing"
        assert fake_crud.rows("transactions")[0]["ipn_dump"]["outcome"] == "unknown"

    async def test_an_echoed_tx_ref_that_differs_is_logged(self, fake_crud):
        provider = _provider(fake_crud)
        _gateway(provider, {CHARGE: _charged("kirak-somethingelse")})

        await provider.charge_off_session(_charge_params(fake_crud))

        assert any("kirak-somethingelse" in str(c) for c in provider.logger.warning.call_args_list)

    async def test_a_card_saved_without_an_email_charges_nothing(self, fake_crud):
        provider = _provider(fake_crud)
        _method(fake_crud, email=None)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.charge_off_session(_charge_params(fake_crud))

        assert (ei.value.code, ei.value.status_code) == ("MISSING_PAYMENT_EMAIL", 400)
        assert calls == []
        assert fake_crud.rows("transactions") == []

    @pytest.mark.parametrize("fields", [
        {"exp_month": 1, "exp_year": 2020},
        {"meta": {"email": EMAIL, "token_expires_at": "2025-01-01T00:00:00+00:00"}},
    ])
    async def test_an_expired_card_or_token_charges_nothing(self, fake_crud, fields):
        provider = _provider(fake_crud)
        _method(fake_crud, **fields)
        calls = _gateway(provider, {})

        with pytest.raises(KirakException) as ei:
            await provider.charge_off_session(_charge_params(fake_crud))

        assert (ei.value.code, ei.value.status_code) == ("PAYMENT_METHOD_EXPIRED", 400)
        assert calls == []
        assert fake_crud.rows("transactions") == []

    async def test_a_card_expiring_this_month_or_with_an_unknown_expiry_is_charged(self, fake_crud):
        now = datetime.now(timezone.utc)
        provider = _provider(fake_crud)
        _method(fake_crud, exp_month=now.month, exp_year=now.year)
        _method(fake_crud, token="flw-t1nf-unknown", exp_month=None, exp_year=None, meta={"email": EMAIL})
        calls = _gateway(provider, {CHARGE: _echo()})

        for method in fake_crud.rows("payment_methods"):
            await provider.charge_off_session(_charge_params(fake_crud, method=dict(method), idempotency_key=method["id"]))

        assert [c.json["token"] for c in calls] == [TOKEN, "flw-t1nf-unknown"]

    @pytest.mark.parametrize("config, key", [
        ({"country": ""}, "country"),
        ({"success_url": "/payment/success"}, "success_url"),
        ({"success_url": ""}, "success_url"),
    ])
    async def test_a_charge_without_country_or_absolute_success_url_is_a_configuration_error(
        self, fake_crud, config, key,
    ):
        """Flutterwave requires both on a tokenized charge."""
        provider = _provider(fake_crud, **config)
        calls = _gateway(provider, {})

        with pytest.raises(ConfigurationError) as ei:
            await provider.charge_off_session(_charge_params(fake_crud))

        assert ei.value.details["config_key"] == f"payments.providers.main.{key}"
        assert calls == []
        assert fake_crud.rows("transactions") == []


class TestChargeOperation:
    """Through the charge_off_session operation, as a caller uses it."""

    async def _saved(self, fake_crud):
        await method_store.save_method(fake_crud, "main", "42", TOKEN, meta={"email": EMAIL})

    async def test_the_same_key_is_replayed_without_a_second_charge(self, fake_crud):
        provider = _provider(fake_crud)
        await self._saved(fake_crud)
        calls = _gateway(provider, {CHARGE: _echo()})
        module = _module(fake_crud, provider)
        params = {"user_id": "42", "amount": 150000, "currency": "NGN", "name": "Usage", "idempotency_key": "k1"}

        first = await _charge_off_session(module, "payments", dict(params), ADMIN)
        second = await _charge_off_session(module, "payments", dict(params), ADMIN)

        assert len(calls) == 1
        assert second["data"]["transaction_id"] == first["data"]["transaction_id"]
        assert second["data"]["gateway_payment_id"] == first["data"]["gateway_payment_id"] == _tx_ref(fake_crud)

    async def test_requires_action_returns_and_replays_flutterwaves_url(self, fake_crud):
        provider = _provider(fake_crud)
        await self._saved(fake_crud)
        calls = _gateway(provider, {CHARGE: _challenged_echo})
        module = _module(fake_crud, provider)
        params = {"user_id": "42", "amount": 150000, "currency": "NGN", "name": "Usage", "idempotency_key": "k1"}

        first = await _charge_off_session(module, "payments", dict(params), ADMIN)
        second = await _charge_off_session(module, "payments", dict(params), ADMIN)

        assert [c.path for c in calls] == [CHARGE[1]]
        assert first["data"]["action_url"] == second["data"]["action_url"] == CHALLENGE_URL
        assert len(fake_crud.rows("transactions")) == 1


class TestChargeWebhooks:
    async def _charge(self, fake_crud, answer):
        provider = _provider(fake_crud)
        routes = {CHARGE: answer}
        _gateway(provider, routes)
        charged = await provider.charge_off_session(_charge_params(fake_crud))
        return provider, routes, charged, _tx_ref(fake_crud)

    async def test_charge_completed_completes_the_off_session_row_once(self, fake_crud):
        provider, routes, charged, tx_ref = await self._charge(fake_crud, _echo())
        routes[("GET", f"/transactions/{CHARGE_ID}/verify")] = _verified(
            tx_id=CHARGE_ID, tx_ref=tx_ref, amount=1500, meta={"kirak_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "kirak_instance": "main"},
        )

        first = await provider.handle_webhook(_event_params(_charge_completed(CHARGE_ID, tx_ref, amount=1500)))
        # A retry whose bytes differ gets past the body-hash dedup; the row stops it.
        second = await provider.handle_webhook(
            _event_params(_charge_completed(CHARGE_ID, tx_ref, amount=1500, narration="retry")),
        )

        assert _event(first) == "payment_completed"
        assert (first["data"]["transaction_id"], first["data"]["amount"]) == (charged["data"]["transaction_id"], 150000)
        assert second["data"]["already_processed"] is True
        [row] = fake_crud.rows("transactions")
        assert (row["payment_status"], row["transaction_id"]) == ("completed", tx_ref)
        assert row["ipn_dump"]["flutterwave_transaction_id"] == CHARGE_ID
        [method] = fake_crud.rows("payment_methods")
        assert method["gateway_method_id"] == TOKEN

    async def test_charge_completed_before_the_response_is_not_downgraded(self, fake_crud):
        provider = _provider(fake_crud)
        routes = {}
        _gateway(provider, routes)
        verify_only = provider._flutterwave_http

        async def fake(method, path, *, json=None, params=None, allow_no_data=False, allow_bare=False, envelope=False):
            if (method, path) == CHARGE:
                tx_ref = json["tx_ref"]
                routes[("GET", f"/transactions/{CHARGE_ID}/verify")] = _verified(
                    tx_id=CHARGE_ID, tx_ref=tx_ref, amount=1500,
                )
                await provider.handle_webhook(_event_params(_charge_completed(CHARGE_ID, tx_ref, amount=1500)))
                return _charged(tx_ref)
            return await verify_only(method, path, json=json, params=params, allow_no_data=allow_no_data)

        provider._flutterwave_http = AsyncMock(side_effect=fake)

        result = await provider.charge_off_session(_charge_params(fake_crud))

        [row] = fake_crud.rows("transactions")
        assert row["payment_status"] == "completed"
        assert result["data"]["status"] == "completed"

    async def test_a_charge_authorized_after_the_challenge_completes(self, fake_crud):
        provider, routes, _, tx_ref = await self._charge(fake_crud, _challenged_echo)
        routes[("GET", f"/transactions/{CHARGE_ID}/verify")] = _verified(tx_id=CHARGE_ID, tx_ref=tx_ref, amount=1500)

        result = await provider.handle_webhook(_event_params(_charge_completed(CHARGE_ID, tx_ref, amount=1500)))

        assert _event(result) == "payment_completed"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_a_failed_challenge_leaves_the_row_waiting_for_the_customer(self, fake_crud):
        """Like a checkout, a failed attempt by the customer does not fail the row: a
        later successful attempt of the same tx_ref still completes it."""
        provider, routes, _, tx_ref = await self._charge(fake_crud, _challenged_echo)
        routes[("GET", f"/transactions/{CHARGE_ID}/verify")] = _verified(
            tx_id=CHARGE_ID, tx_ref=tx_ref, amount=1500, status="failed",
        )
        routes[("GET", f"/transactions/{CHARGE_ID + 1}/verify")] = _verified(
            tx_id=CHARGE_ID + 1, tx_ref=tx_ref, amount=1500,
        )

        failed = await provider.handle_webhook(
            _event_params(_charge_completed(CHARGE_ID, tx_ref, status="failed", amount=1500)),
        )
        row = fake_crud.rows("transactions")[0]
        assert failed["data"]["event_type"] == "charge.completed.failed_attempt"
        assert _event(failed) is None
        assert row["payment_status"] == "requires_action"
        assert row["ipn_dump"]["last_failed_attempt"]["flutterwave_transaction_id"] == CHARGE_ID

        completed = await provider.handle_webhook(_event_params(_charge_completed(CHARGE_ID + 1, tx_ref, amount=1500)))

        assert _event(completed) == "payment_completed"
        assert row["payment_status"] == "completed"

    async def test_a_failed_charge_of_a_processing_row_fails_it_once(self, fake_crud):
        """No customer is there to try again: the verified failure is the outcome."""
        provider, routes, _, tx_ref = await self._charge(fake_crud, _unavailable(503))
        routes[("GET", f"/transactions/{CHARGE_ID}/verify")] = _verified(
            tx_id=CHARGE_ID, tx_ref=tx_ref, amount=1500, status="failed", processor_response="Insufficient Funds",
        )

        first = await provider.handle_webhook(
            _event_params(_charge_completed(CHARGE_ID, tx_ref, status="failed", amount=1500)),
        )
        second = await provider.handle_webhook(
            _event_params(_charge_completed(CHARGE_ID, tx_ref, status="failed", amount=1500, narration="retry")),
        )

        assert _event(first) == "payment_failed"
        assert (first["data"]["transaction_id"], first["data"]["decline_code"]) == ("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "Insufficient Funds")
        assert _event(second) is None
        [row] = fake_crud.rows("transactions")
        assert (row["payment_status"], row["ipn_dump"]["decline_code"]) == ("failed", "Insufficient Funds")
        assert _replay(row)["data"]["decline_code"] == "Insufficient Funds"

    async def test_a_failed_charge_that_is_not_confirmed_does_not_fail_the_row(self, fake_crud):
        provider, routes, _, tx_ref = await self._charge(fake_crud, _echo())
        routes[("GET", f"/transactions/{CHARGE_ID}/verify")] = _verified(
            tx_id=CHARGE_ID, tx_ref=tx_ref, amount=1500, status="failed",
            meta={"kirak_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0063", "kirak_instance": "main"},
        )

        result = await provider.handle_webhook(
            _event_params(_charge_completed(CHARGE_ID, tx_ref, status="failed", amount=1500)),
        )

        assert _event(result) is None
        assert fake_crud.rows("transactions")[0]["payment_status"] == "processing"

    async def test_a_later_success_still_completes_a_failed_row(self, fake_crud):
        provider, routes, _, tx_ref = await self._charge(fake_crud, _echo(status="failed"))
        routes[("GET", f"/transactions/{CHARGE_ID}/verify")] = _verified(tx_id=CHARGE_ID, tx_ref=tx_ref, amount=1500)

        result = await provider.handle_webhook(_event_params(_charge_completed(CHARGE_ID, tx_ref, amount=1500)))

        assert _event(result) == "payment_completed"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"

    async def test_verify_payment_fails_a_processing_row_whose_charge_failed(self, fake_crud):
        provider, routes, _, tx_ref = await self._charge(fake_crud, _unavailable())
        routes[("GET", "/transactions/verify_by_reference")] = _verified(
            tx_id=CHARGE_ID, tx_ref=tx_ref, amount=1500, status="failed",
        )

        result = await provider.verify_payment({"payment_id": tx_ref})

        assert (result["data"]["status"], result["data"]["outcome"]) == ("failed", "failed")

    @pytest.mark.parametrize("meta", [
        {"kirak_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "kirak_instance": "other"},
        json.dumps({"kirak_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0063", "kirak_instance": "main"}),
    ])
    async def test_verify_meta_naming_another_row_or_instance_is_not_confirmed(self, fake_crud, meta):
        provider, routes, _, tx_ref = await self._charge(fake_crud, _echo())
        routes[("GET", f"/transactions/{CHARGE_ID}/verify")] = _verified(
            tx_id=CHARGE_ID, tx_ref=tx_ref, amount=1500, meta=meta,
        )

        result = await provider.handle_webhook(_event_params(_charge_completed(CHARGE_ID, tx_ref, amount=1500)))

        assert result["data"]["event_type"] == "charge.completed.unconfirmed"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "processing"

    async def test_an_off_session_row_of_another_instance_is_foreign(self, fake_crud):
        other = _provider(fake_crud, name="other")
        _method(fake_crud, service="other")
        _gateway(other, {CHARGE: _echo()})
        await other.charge_off_session(_charge_params(fake_crud))
        tx_ref = _tx_ref(fake_crud)
        provider = _provider(fake_crud)
        calls = _gateway(provider, {})

        result = await provider.handle_webhook(_event_params(_charge_completed(CHARGE_ID, tx_ref, amount=1500)))

        assert result["data"]["already_processed"] is True
        assert calls == []
        assert fake_crud.rows("transactions")[0]["payment_status"] == "processing"


class TestOffSessionFailureRule:
    """A verified failed charge fails an off-session row only when it is the charge
    the row holds, the row holds no verified success, and the row is PROCESSING."""

    async def _charge(self, fake_crud, answer):
        provider = _provider(fake_crud)
        routes = {CHARGE: answer}
        _gateway(provider, routes)
        await provider.charge_off_session(_charge_params(fake_crud))
        return provider, routes, _tx_ref(fake_crud)

    async def test_a_late_failed_attempt_does_not_fail_a_row_whose_success_was_verified(self, fake_crud):
        """Attempt A fails, attempt B succeeds; B is verified (PROCESSING) before A's
        webhook arrives. A must not fail the row: B's webhook completes it."""
        provider, routes, tx_ref = await self._charge(fake_crud, _challenged_echo)
        attempt_a, attempt_b = CHARGE_ID, CHARGE_ID + 1
        routes[("GET", f"/transactions/{attempt_a}/verify")] = _verified(
            tx_id=attempt_a, tx_ref=tx_ref, amount=1500, status="failed",
        )
        routes[("GET", f"/transactions/{attempt_b}/verify")] = _verified(tx_id=attempt_b, tx_ref=tx_ref, amount=1500)

        verified = await provider.verify_payment({"payment_id": tx_ref, "flutterwave_transaction_id": attempt_b})
        late = await provider.handle_webhook(
            _event_params(_charge_completed(attempt_a, tx_ref, status="failed", amount=1500)),
        )
        row = fake_crud.rows("transactions")[0]
        status_after_late = row["payment_status"]
        completed = await provider.handle_webhook(_event_params(_charge_completed(attempt_b, tx_ref, amount=1500)))

        assert verified["data"]["status"] == "processing"
        assert _event(late) is None
        assert status_after_late == "processing"
        assert _event(completed) == "payment_completed"
        assert row["payment_status"] == "completed"

    async def test_a_failed_charge_other_than_the_stored_one_does_not_fail_the_row(self, fake_crud):
        provider, routes, tx_ref = await self._charge(fake_crud, _echo(status="pending"))
        other = CHARGE_ID + 5
        routes[("GET", f"/transactions/{other}/verify")] = _verified(
            tx_id=other, tx_ref=tx_ref, amount=1500, status="failed",
        )

        result = await provider.handle_webhook(
            _event_params(_charge_completed(other, tx_ref, status="failed", amount=1500)),
        )

        assert _event(result) is None
        assert fake_crud.rows("transactions")[0]["payment_status"] == "processing"

    async def test_the_pending_charge_itself_failing_fails_the_row(self, fake_crud):
        provider, routes, tx_ref = await self._charge(fake_crud, _echo(status="pending"))
        routes[("GET", f"/transactions/{CHARGE_ID}/verify")] = _verified(
            tx_id=CHARGE_ID, tx_ref=tx_ref, amount=1500, status="failed",
        )

        result = await provider.handle_webhook(
            _event_params(_charge_completed(CHARGE_ID, tx_ref, status="failed", amount=1500)),
        )

        assert _event(result) == "payment_failed"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "failed"

    async def test_a_failed_charge_while_the_call_is_in_flight_is_redelivered(self, fake_crud):
        """The row is still PENDING: the tokenized call has not answered yet."""
        provider = _provider(fake_crud)
        _saving_row(fake_crud, transaction_type="off_session", amount=150000, payment_meta={})
        calls = _gateway(provider, {VERIFY: _verified(amount=1500, status="failed")})

        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook(_event_params(_charge_completed(status="failed", amount=1500)))

        assert ei.value.code == "WEBHOOK_EVENT_PROCESSING_FAILED"
        assert [c.path for c in calls] == [VERIFY[1]]
        row = fake_crud.rows("transactions")[0]
        assert (row["payment_status"], row["ipn_dump"]) == ("pending", {})
        assert fake_crud.rows("webhook_events") == []

    async def test_the_failure_rule_rereads_the_row_before_writing(self, fake_crud):
        """A success verified by another request after this one read the row stops it."""
        provider, routes, tx_ref = await self._charge(fake_crud, _unavailable())
        stale = dict(fake_crud.rows("transactions")[0])
        fake_crud.rows("transactions")[0]["ipn_dump"] = {
            "tx_ref": tx_ref, "flutterwave_transaction_id": CHARGE_ID + 1, "status": "successful",
        }
        failed = _verified(tx_id=CHARGE_ID, tx_ref=tx_ref, amount=1500, status="failed")

        written = await provider._fail_off_session(stale, failed)

        assert written is False
        assert fake_crud.rows("transactions")[0]["payment_status"] == "processing"

    async def test_a_success_only_the_charge_call_reported_does_not_block_a_verified_failure(self, fake_crud):
        """The tokenized-charges answer is not a verify: verify saying the same charge
        failed is the outcome."""
        provider, routes, tx_ref = await self._charge(fake_crud, _echo())
        routes[("GET", f"/transactions/{CHARGE_ID}/verify")] = _verified(
            tx_id=CHARGE_ID, tx_ref=tx_ref, amount=1500, status="failed",
        )

        result = await provider.handle_webhook(
            _event_params(_charge_completed(CHARGE_ID, tx_ref, status="failed", amount=1500)),
        )

        assert _event(result) == "payment_failed"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "failed"

    async def test_a_verified_success_blocks_a_later_failure_of_the_same_charge(self, fake_crud):
        provider, routes, tx_ref = await self._charge(fake_crud, _unavailable())
        verify = ("GET", f"/transactions/{CHARGE_ID}/verify")
        routes[verify] = _verified(tx_id=CHARGE_ID, tx_ref=tx_ref, amount=1500)
        await provider.verify_payment({"payment_id": tx_ref, "flutterwave_transaction_id": CHARGE_ID})
        routes[verify] = _verified(tx_id=CHARGE_ID, tx_ref=tx_ref, amount=1500, status="failed")

        result = await provider.handle_webhook(
            _event_params(_charge_completed(CHARGE_ID, tx_ref, status="failed", amount=1500)),
        )

        assert _event(result) is None
        assert fake_crud.rows("transactions")[0]["payment_status"] == "processing"


class TestTokenTimes:
    """Times without a zone are read as UTC."""

    async def test_a_naive_charge_time_is_read_as_utc(self, fake_crud):
        provider = _provider(fake_crud)
        _saving_row(fake_crud)
        naive = CHARGED_AT.replace(tzinfo=None, microsecond=0)
        _gateway(provider, {VERIFY: _verified(created_at=naive.isoformat())})

        await provider.handle_webhook(_event_params(_charge_completed()))

        expires = datetime.fromisoformat(fake_crud.rows("payment_methods")[0]["meta"]["token_expires_at"])
        assert expires == naive.replace(tzinfo=timezone.utc) + timedelta(days=365)

    @pytest.mark.parametrize("days, expired", [(-1, True), (30, False)])
    async def test_a_naive_token_expiry_is_read_as_utc(self, fake_crud, days, expired):
        provider = _provider(fake_crud)
        naive = (datetime.now(timezone.utc) + timedelta(days=days)).replace(tzinfo=None).isoformat()
        _method(fake_crud, meta={"email": EMAIL, "token_expires_at": naive})
        calls = _gateway(provider, {CHARGE: _echo()})

        if expired:
            with pytest.raises(KirakException) as ei:
                await provider.charge_off_session(_charge_params(fake_crud))
            assert ei.value.code == "PAYMENT_METHOD_EXPIRED"
            assert calls == []
            return
        await provider.charge_off_session(_charge_params(fake_crud))
        assert len(calls) == 1


class TestTokenDedupAndOwner:
    """Which token of a card is kept, and tokens another user holds."""

    async def test_a_token_saved_late_that_expires_sooner_is_the_one_revoked(self, fake_crud):
        """An older checkout's webhook handled after a newer one's: the token that
        lives longer is kept, whichever was saved last."""
        provider = _provider(fake_crud)
        longer = (datetime.now(timezone.utc) + timedelta(days=360)).isoformat()
        _method(fake_crud, token="flw-t1nf-newer", meta={
            "email": EMAIL, "card_identity": IDENTITY, "token_expires_at": longer,
        })
        _saving_row(fake_crud)
        _gateway(provider, {VERIFY: _verified()})

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert _event(result) == "payment_completed"
        methods = {m["gateway_method_id"]: m for m in fake_crud.rows("payment_methods")}
        assert (methods["flw-t1nf-newer"]["status"], methods["flw-t1nf-newer"]["is_default"]) == ("active", True)
        assert (methods[TOKEN]["status"], methods[TOKEN]["is_default"]) == ("revoked", False)

    async def test_the_default_moves_to_the_kept_token_before_the_saved_one_is_revoked(self, fake_crud, monkeypatch):
        """The just-saved token became the default; it must hand it to the kept one, not
        let revoking promote another card."""
        provider = _provider(fake_crud)
        longer = (datetime.now(timezone.utc) + timedelta(days=360)).isoformat()
        kept = _method(fake_crud, token="flw-t1nf-newer", meta={
            "email": EMAIL, "card_identity": IDENTITY, "token_expires_at": longer,
        })
        kept["is_default"] = False
        _saving_row(fake_crud)
        _gateway(provider, {VERIFY: _verified()})
        original = method_store.revoke_method
        defaults_at_revoke = []

        async def revoke(crud, service, gateway_method_id):
            defaults_at_revoke.append(
                sorted(m["gateway_method_id"] for m in fake_crud.rows("payment_methods") if m.get("is_default"))
            )
            return await original(crud, service, gateway_method_id)

        monkeypatch.setattr(method_store, "revoke_method", revoke)

        await provider.handle_webhook(_event_params(_charge_completed()))

        assert defaults_at_revoke == [["flw-t1nf-newer"]]
        methods = {m["gateway_method_id"]: m for m in fake_crud.rows("payment_methods")}
        assert methods[TOKEN]["status"] == "revoked"
        assert (methods["flw-t1nf-newer"]["status"], methods["flw-t1nf-newer"]["is_default"]) == ("active", True)

    @pytest.mark.parametrize("status", ["active", "PENDING"])
    async def test_a_token_saved_for_another_user_is_not_written(self, fake_crud, status):
        """save_method matches on instance + token only: writing would reactivate a card
        user 7 removed, with user 42's consent. Checked before anything is written."""
        provider = _provider(fake_crud)
        theirs = _method(fake_crud, user_id="7", status=status, consent={"text_version": "theirs"})
        before = dict(theirs, meta=dict(theirs["meta"]))
        _saving_row(fake_crud)
        _gateway(provider, {VERIFY: _verified()})

        result = await provider.handle_webhook(_event_params(_charge_completed()))

        assert _event(result) == "payment_completed"
        assert fake_crud.rows("payment_methods") == [before]
        assert any("another user" in str(c) for c in provider.logger.warning.call_args_list)


class TestCountryConfig:
    """The merchant country, checked at startup."""

    @pytest.mark.parametrize("country", ["NGA", "N1", "Nigeria", "1G"])
    def test_an_invalid_country_fails_early(self, fake_crud, country):
        with pytest.raises(ConfigurationError) as ei:
            _provider(fake_crud, country=country)

        assert ei.value.details["config_key"] == "payments.providers.main.country"

    @pytest.mark.parametrize("country, stored", [("ng", "NG"), ("", "")])
    def test_a_valid_or_absent_country_is_accepted(self, fake_crud, country, stored):
        assert _provider(fake_crud, country=country).country == stored


class TestCompletedOffSessionRow:
    """Refunds and chargebacks of a completed off-session charge, found by its tx_ref
    and the charge id stored at completion like a checkout's."""

    async def _completed(self, fake_crud):
        provider = _provider(fake_crud)
        routes = {CHARGE: _echo()}
        _gateway(provider, routes)
        await provider.charge_off_session(_charge_params(fake_crud))
        tx_ref = _tx_ref(fake_crud)
        routes[("GET", f"/transactions/{CHARGE_ID}/verify")] = _verified(tx_id=CHARGE_ID, tx_ref=tx_ref, amount=1500)
        await provider.handle_webhook(_event_params(_charge_completed(CHARGE_ID, tx_ref, amount=1500)))
        assert fake_crud.rows("transactions")[0]["payment_status"] == "completed"
        return provider, routes, tx_ref

    @staticmethod
    def _refund(status="completed-mpgs"):
        return {"id": 99025, "amount_refunded": 1500, "status": status, "transaction_id": CHARGE_ID}

    async def test_refund_payment_refunds_the_charge(self, fake_crud):
        provider, routes, tx_ref = await self._completed(fake_crud)
        routes[("POST", f"/transactions/{CHARGE_ID}/refund")] = self._refund()

        result = await provider.refund_payment({"payment_id": tx_ref})

        assert result["data"]["payment_status"] == "refunded"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "refunded"

    async def test_the_refund_webhook_records_the_refund(self, fake_crud):
        provider, routes, _ = await self._completed(fake_crud)
        routes[("GET", "/refunds/99025")] = self._refund()

        result = await provider.handle_webhook(_event_params({
            "id": 99025, "AmountRefunded": 1500, "status": "completed", "TransactionId": CHARGE_ID,
        }))

        assert _event(result) == "refund_completed"
        assert fake_crud.rows("transactions")[0]["payment_status"] == "refunded"

    async def test_a_chargeback_is_reported(self, fake_crud):
        provider, routes, tx_ref = await self._completed(fake_crud)
        flw_ref = "FLW-M03K-02c21a8095c7e064b8b9714db834080b"
        # A list of answers: the one answer is the listed chargebacks.
        routes[("GET", "/chargebacks")] = [[{
            "id": 22221, "amount": 1500, "flw_ref": flw_ref, "status": "initiated", "stage": "new",
            "transaction_id": CHARGE_ID, "tx_ref": tx_ref,
        }]]

        result = await provider.handle_webhook(_event_params({
            "event": "chargeback.initiated", "data": {"id": 22221, "flw_ref": flw_ref, "status": "initiated"},
        }))

        assert _event(result) == "dispute_created"
        assert (result["data"]["transaction_id"], result["data"]["amount"]) == ("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", 150000)
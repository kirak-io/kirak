# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The saved-method and charge_off_session operations, called directly."""
import logging
from types import SimpleNamespace

import pytest

from kirak.core.context import set_request_context
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import AuthenticationError, KirakException, PermissionDenied
from kirak.core.manifest import PaymentsManifest
from kirak.payments.operations.initiate_payment import _initiate_payment
from kirak.payments.operations.payment_methods import (
    MAX_IDEMPOTENCY_KEY_LENGTH,
    _attach_payment_method,
    _charge_off_session,
    _detach_payment_method,
    _list_payment_methods,
    _set_default_payment_method,
    _setup_payment_method,
)
from kirak.payments.payments import CONNECT_PROVIDER_TYPE, Payments
from kirak.payments.providers.base import PaymentProvider
from kirak.payments.providers.capabilities import SupportsOffSessionCharge, SupportsPaymentMethods
from kirak.payments.utils import method_store
from tests.test_payments.conftest import FakeCrud

USER = {"role": "user", "user_id": "42"}
OTHER = {"role": "user", "user_id": "7"}
ADMIN = {"role": "admin", "user_id": "1"}
CONSENT = {"text_version": "v1"}
CHARGE = {"user_id": "42", "amount": 1500, "currency": "usd", "name": "Usage", "idempotency_key": "k1"}


class _Provider(SupportsPaymentMethods, SupportsOffSessionCharge):
    TYPE_NAME = "fake"
    SAVES_DURING_PAYMENT = True

    def __init__(self, charge_status="processing"):
        self.calls = []
        self.charge_status = charge_status
        self.next_tid = 100

    async def initiate_payment(self, params):
        self.calls.append(("initiate_payment", dict(params)))
        return create_success_response(data={"url": "https://pay.example/recover", "transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f03e7"})

    async def start_payment_method_setup(self, params):
        self.calls.append(("setup", dict(params)))
        return create_success_response(data={"url": "https://pay.example/setup"})

    async def attach_payment_method(self, params):
        self.calls.append(("attach", dict(params)))
        return create_success_response(data={"payment_method_id": 1, "gateway_method_id": "pm_x"})

    async def detach_payment_method(self, params):
        self.calls.append(("detach", dict(params)))
        return create_success_response(data={})

    async def set_default_payment_method(self, params):
        self.calls.append(("default", dict(params)))
        return create_success_response(data={})

    async def charge_off_session(self, params):
        self.calls.append(("charge", dict(params)))
        self.next_tid += 1
        return create_success_response(data={
            "transaction_id": f"0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f{self.next_tid:04x}", "status": self.charge_status, "gateway_payment_id": "pi_1",
        })


class _PlainProvider:
    TYPE_NAME = "plain"

    async def initiate_payment(self, params):
        return create_success_response(data={"url": "u", "transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"})


class _FlakyProvider(SupportsOffSessionCharge):
    """Simulates a provider whose _save_off_session_transaction insert succeeds but the
    gateway call itself then times out -- the PENDING row it created carries
    idempotency_key, same as the real PaymentProvider._save_off_session_transaction."""
    TYPE_NAME = "fake"

    def __init__(self, fake_crud):
        self.fake_crud = fake_crud
        self.calls = []

    async def charge_off_session(self, params):
        self.calls.append(("charge", dict(params)))
        created = await self.fake_crud.create("transactions", {
            "user_id": 42,
            "payment_status": "pending",
            "idempotency_key": params["idempotency_key"],
            "transaction_type": "off_session",
        })
        self.transaction_id = created["data"]["id"]
        raise RuntimeError("gateway timeout")


class _RowProvider(_Provider):
    """Writes its own transactions row (as a real provider does) with the outcome it
    reports, so a replay can be checked against what the first call returned."""

    def __init__(self, fake_crud, charge_status, ipn_dump=None):
        super().__init__(charge_status)
        self.fake_crud = fake_crud
        self.ipn_dump = ipn_dump or {}

    async def charge_off_session(self, params):
        self.calls.append(("charge", dict(params)))
        created = await self.fake_crud.create("transactions", {
            "user_id": 42,
            "payment_status": self.charge_status,
            "idempotency_key": params["idempotency_key"],
            "transaction_type": "off_session",
            "transaction_id": "pi_1",
            "ipn_dump": self.ipn_dump,
            "payment_meta": {"payment_method_id": 1},
        })
        data = {"transaction_id": created["data"]["id"], "status": self.charge_status, "gateway_payment_id": "pi_1"}
        if self.ipn_dump.get("decline_code"):
            data["decline_code"] = self.ipn_dump["decline_code"]
        return create_success_response(data=data)


class _RacingCrud(FakeCrud):
    """A concurrent call with the same idempotency_key inserts its row between this
    call's replay check and its own insert, and the unique idempotency_scope then
    rejects this call's insert."""

    async def create(self, model, data, **options):
        payload = {"data": data, **options}
        if model == "transactions":
            await super().create(model, {
                **payload["data"], "payment_status": "processing", "transaction_id": "pi_winner",
            })
            raise RuntimeError("Duplicate entry for key 'idempotency_scope'")
        return await super().create(model, data, **options)


class _GatewayProvider(PaymentProvider, SupportsOffSessionCharge):
    """Real PaymentProvider._save_off_session_transaction ahead of a gateway call."""
    TYPE_NAME = "fake"

    def __init__(self, fake_crud):
        super().__init__({"name": "main"}, payments=SimpleNamespace(_kirak=fake_crud, logger=logging.getLogger("kirak.test")))
        self.gateway_calls = 0

    async def initiate_payment(self, params):
        return {}

    async def verify_payment(self, params):
        return {}

    async def refund_payment(self, params):
        return {}

    async def handle_webhook(self, params):
        return {}

    async def charge_off_session(self, params):
        tid = await self._save_off_session_transaction(params)
        self.gateway_calls += 1
        return self._off_session_result(tid, "processing", "pi_loser")


def _module(fake_crud, provider=None, require_auth=True):
    manifest = PaymentsManifest(require_auth=require_auth)
    module = Payments(kirak_instance=SimpleNamespace(manifest=SimpleNamespace(payments=manifest)))
    module._kirak = fake_crud
    provider = provider or _Provider()
    module._get_provider = lambda name=None: provider
    return module, provider


async def _saved(fake_crud, user_id=42, gateway_id="pm_1", service="main"):
    row, _ = await method_store.save_method(fake_crud, service, user_id, gateway_id, gateway_customer_id="cus_1")
    return row


@pytest.fixture(autouse=True)
def _no_request():
    set_request_context(None)
    yield
    set_request_context(None)


class TestSetupAndAttach:
    async def test_setup_requires_consent(self, fake_crud):
        module, provider = _module(fake_crud)
        with pytest.raises(KirakException) as ei:
            await _setup_payment_method(module, "payments", {"user_id": "42"}, USER)
        assert ei.value.code == "CONSENT_REQUIRED"
        assert provider.calls == []

    async def test_setup_passes_recorded_consent(self, fake_crud):
        module, provider = _module(fake_crud)
        set_request_context(SimpleNamespace(headers={"user-agent": "ua"}, client=SimpleNamespace(host="1.2.3.4")))
        result = await _setup_payment_method(module, "payments", {"user_id": "42", "consent": CONSENT}, USER)
        assert result["data"]["url"] == "https://pay.example/setup"
        consent = provider.calls[0][1]["consent"]
        assert consent["text_version"] == "v1"
        assert consent["ip"] == "1.2.3.4"
        assert consent["user_agent"] == "ua"
        assert consent["agreed_at"]

    async def test_setup_ignores_caller_supplied_agreed_at(self, fake_crud):
        module, provider = _module(fake_crud)
        consent = {"text_version": "v1", "agreed_at": "2001-01-01T00:00:00+00:00"}
        await _setup_payment_method(module, "payments", {"user_id": "42", "consent": consent}, USER)
        assert provider.calls[0][1]["consent"]["agreed_at"] != "2001-01-01T00:00:00+00:00"

    async def test_setup_for_another_user_is_403(self, fake_crud):
        module, _ = _module(fake_crud)
        with pytest.raises(PermissionDenied):
            await _setup_payment_method(module, "payments", {"user_id": "42", "consent": CONSENT}, OTHER)

    async def test_setup_on_a_provider_without_methods_is_501(self, fake_crud):
        module, _ = _module(fake_crud, provider=_PlainProvider())
        with pytest.raises(KirakException) as ei:
            await _setup_payment_method(module, "payments", {"user_id": "42", "consent": CONSENT}, USER)
        assert ei.value.status_code == 501

    async def test_attach_requires_token(self, fake_crud):
        module, _ = _module(fake_crud)
        with pytest.raises(KirakException) as ei:
            await _attach_payment_method(module, "payments", {"user_id": "42", "consent": CONSENT}, USER)
        assert ei.value.code == "MISSING_PAYMENT_METHOD_TOKEN"


class TestListDetachDefault:
    async def test_list_own_methods(self, fake_crud):
        module, _ = _module(fake_crud)
        row = await _saved(fake_crud)
        result = await _list_payment_methods(module, "payments", {"user_id": "42"}, USER)
        methods = result["data"]["payment_methods"]
        assert [m["id"] for m in methods] == [row["id"]]
        assert "consent" not in methods[0]
        assert "gateway_method_id" not in methods[0]

    async def test_list_someone_elses_methods_is_403(self, fake_crud):
        module, _ = _module(fake_crud)
        with pytest.raises(PermissionDenied):
            await _list_payment_methods(module, "payments", {"user_id": "42"}, OTHER)

    async def test_guest_is_401(self, fake_crud):
        module, _ = _module(fake_crud)
        with pytest.raises(AuthenticationError):
            await _list_payment_methods(module, "payments", {"user_id": "42"}, {"role": "guest"})

    async def test_detach_calls_gateway_then_revokes(self, fake_crud):
        module, provider = _module(fake_crud)
        row = await _saved(fake_crud)
        result = await _detach_payment_method(module, "payments", {"payment_method_id": row["id"]}, USER)
        assert provider.calls[0][0] == "detach"
        assert provider.calls[0][1]["method"]["gateway_method_id"] == "pm_1"
        assert result["data"]["status"] == method_store.METHOD_REVOKED
        assert fake_crud.rows("payment_methods")[0]["status"] == method_store.METHOD_REVOKED

    async def test_detach_resolves_provider_from_the_methods_own_service(self, fake_crud):
        module, provider = _module(fake_crud)
        requested_names = []
        module._get_provider = lambda name=None: (requested_names.append(name), provider)[1]
        row = await _saved(fake_crud, service="main")
        await _detach_payment_method(module, "payments", {"payment_method_id": row["id"], "provider": "other"}, USER)
        assert requested_names == ["main"]

    async def test_detach_someone_elses_method_is_403_without_gateway_call(self, fake_crud):
        module, provider = _module(fake_crud)
        row = await _saved(fake_crud)
        with pytest.raises(PermissionDenied):
            await _detach_payment_method(module, "payments", {"payment_method_id": row["id"]}, OTHER)
        assert provider.calls == []

    async def test_set_default(self, fake_crud):
        module, provider = _module(fake_crud)
        await _saved(fake_crud, gateway_id="pm_1")
        second = await _saved(fake_crud, gateway_id="pm_2")
        await _set_default_payment_method(module, "payments", {"payment_method_id": second["id"]}, USER)
        assert provider.calls[0][0] == "default"
        assert (await method_store.default_method(fake_crud, 42))["gateway_method_id"] == "pm_2"


class TestChargeOffSession:
    async def test_user_cannot_charge_even_themselves(self, fake_crud):
        module, provider = _module(fake_crud)
        await _saved(fake_crud)
        with pytest.raises(PermissionDenied):
            await _charge_off_session(module, "payments", dict(CHARGE), USER)
        assert provider.calls == []

    async def test_idempotency_key_is_required(self, fake_crud):
        module, _ = _module(fake_crud)
        params = dict(CHARGE)
        params.pop("idempotency_key")
        with pytest.raises(KirakException) as ei:
            await _charge_off_session(module, "payments", params, ADMIN)
        assert ei.value.code == "MISSING_IDEMPOTENCY_KEY"

    async def test_idempotency_key_over_limit_is_rejected(self, fake_crud):
        module, provider = _module(fake_crud)
        await _saved(fake_crud)
        params = dict(CHARGE, idempotency_key="k" * (MAX_IDEMPOTENCY_KEY_LENGTH + 1))
        with pytest.raises(KirakException) as ei:
            await _charge_off_session(module, "payments", params, ADMIN)
        assert ei.value.code == "INVALID_IDEMPOTENCY_KEY"
        assert ei.value.status_code == 400
        assert provider.calls == []
        assert fake_crud.rows("transactions") == []

    async def test_idempotency_key_at_limit_is_accepted(self, fake_crud):
        module, provider = _module(fake_crud)
        await _saved(fake_crud)
        params = dict(CHARGE, idempotency_key="k" * MAX_IDEMPOTENCY_KEY_LENGTH)
        await _charge_off_session(module, "payments", params, ADMIN)
        assert len(provider.calls) == 1

    async def test_charges_the_default_method(self, fake_crud):
        module, provider = _module(fake_crud)
        row = await _saved(fake_crud)
        result = await _charge_off_session(module, "payments", dict(CHARGE), ADMIN)
        sent = provider.calls[0][1]
        assert sent["method"]["id"] == row["id"]
        assert sent["currency"] == "USD"
        assert sent["amount"] == 1500
        assert sent["initiated_by"] == {"role": "admin", "user_id": "1"}
        assert result["data"]["status"] == "processing"

    async def test_no_default_is_400(self, fake_crud):
        module, _ = _module(fake_crud)
        with pytest.raises(KirakException) as ei:
            await _charge_off_session(module, "payments", dict(CHARGE), ADMIN)
        assert ei.value.code == "NO_DEFAULT_PAYMENT_METHOD"

    async def test_revoked_method_is_404_without_gateway_call(self, fake_crud):
        module, provider = _module(fake_crud)
        row = await _saved(fake_crud)
        await method_store.revoke_method(fake_crud, "main", "pm_1")
        with pytest.raises(KirakException) as ei:
            await _charge_off_session(module, "payments", dict(CHARGE, payment_method_id=row["id"]), ADMIN)
        assert ei.value.status_code == 404
        assert provider.calls == []

    async def test_other_users_method_is_404(self, fake_crud):
        module, provider = _module(fake_crud)
        row = await _saved(fake_crud, user_id=7)
        with pytest.raises(KirakException) as ei:
            await _charge_off_session(module, "payments", dict(CHARGE, payment_method_id=row["id"]), ADMIN)
        assert ei.value.code == "PAYMENT_METHOD_NOT_FOUND"
        assert provider.calls == []

    async def test_provider_mismatch_is_400(self, fake_crud):
        module, _ = _module(fake_crud)
        await _saved(fake_crud)
        with pytest.raises(KirakException) as ei:
            await _charge_off_session(module, "payments", dict(CHARGE, provider="other"), ADMIN)
        assert ei.value.code == "PROVIDER_MISMATCH"

    async def test_same_idempotency_key_replays(self, fake_crud):
        module, provider = _module(fake_crud)
        await _saved(fake_crud)
        first = await _charge_off_session(module, "payments", dict(CHARGE), ADMIN)
        # The provider's own transaction row is what the replay lookup finds.
        fake_crud.rows("transactions").append({
            "id": first["data"]["transaction_id"], "user_id": 42, "payment_status": "processing",
            "idempotency_key": "k1", "transaction_type": "off_session",
        })
        second = await _charge_off_session(module, "payments", dict(CHARGE), ADMIN)
        assert len([c for c in provider.calls if c[0] == "charge"]) == 1
        assert second["data"]["transaction_id"] == first["data"]["transaction_id"]
        assert second["data"]["status"] == "processing"

    async def test_a_checkout_with_the_same_key_is_not_a_replay(self, fake_crud):
        """A merchant using an order id as the key for its checkout and, later, for an
        off-session charge must get the charge, not the checkout back."""
        module, provider = _module(fake_crud)
        await _saved(fake_crud)
        fake_crud.rows("transactions").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0384", "user_id": 42, "payment_status": "pending", "idempotency_key": "k1",
            "transaction_type": "one_time",
        })
        result = await _charge_off_session(module, "payments", dict(CHARGE), ADMIN)
        assert len([c for c in provider.calls if c[0] == "charge"]) == 1
        assert result["data"]["transaction_id"] != 900

    async def test_requires_action_gets_a_recovery_url(self, fake_crud):
        module, provider = _module(fake_crud, provider=_Provider(charge_status="requires_action"))
        await _saved(fake_crud)
        result = await _charge_off_session(module, "payments", dict(CHARGE), ADMIN)
        assert result["data"]["action_url"] == "https://pay.example/recover"
        recovery = [c for c in provider.calls if c[0] == "initiate_payment"][0][1]
        assert recovery["payment_meta"] == {"recovers_transaction_id": result["data"]["transaction_id"]}
        assert recovery["amount"] == 1500

    async def test_not_supported_provider_is_501(self, fake_crud):
        module, _ = _module(fake_crud, provider=_PlainProvider())
        await _saved(fake_crud)
        with pytest.raises(KirakException) as ei:
            await _charge_off_session(module, "payments", dict(CHARGE), ADMIN)
        assert ei.value.status_code == 501

    async def test_merchant_identifier_needs_a_connect_provider(self, fake_crud):
        """A saved method on a plain (non-Connect) provider must not silently charge
        the platform account in full when the caller passes a merchant identifier."""
        module, provider = _module(fake_crud)
        await _saved(fake_crud)
        with pytest.raises(KirakException) as ei:
            await _charge_off_session(module, "payments", dict(CHARGE, merchant_user_id=99), ADMIN)
        assert ei.value.code == "MERCHANT_NOT_SUPPORTED"
        assert provider.calls == []

    async def test_stripe_account_id_also_needs_a_connect_provider(self, fake_crud):
        module, provider = _module(fake_crud)
        await _saved(fake_crud)
        with pytest.raises(KirakException) as ei:
            await _charge_off_session(module, "payments", dict(CHARGE, stripe_account_id="acct_1"), ADMIN)
        assert ei.value.code == "MERCHANT_NOT_SUPPORTED"
        assert provider.calls == []

    async def test_connect_provider_accepts_merchant_identifier(self, fake_crud):
        provider = _Provider()
        provider.TYPE_NAME = CONNECT_PROVIDER_TYPE
        module, provider = _module(fake_crud, provider=provider)
        await _saved(fake_crud)
        result = await _charge_off_session(module, "payments", dict(CHARGE, merchant_user_id=99), ADMIN)
        assert provider.calls[0][0] == "charge"
        assert result["data"]["status"] == "processing"

    async def test_retry_after_a_failed_gateway_call_replays(self, fake_crud):
        provider = _FlakyProvider(fake_crud)
        module, _ = _module(fake_crud, provider=provider)
        await _saved(fake_crud)
        with pytest.raises(KirakException):
            await _charge_off_session(module, "payments", dict(CHARGE), ADMIN)
        result = await _charge_off_session(module, "payments", dict(CHARGE), ADMIN)
        assert len([c for c in provider.calls if c[0] == "charge"]) == 1
        assert result["data"]["transaction_id"] == provider.transaction_id

    async def test_concurrent_same_key_insert_replays_the_winner(self, fake_crud):
        crud = _RacingCrud()
        provider = _GatewayProvider(crud)
        module, _ = _module(crud, provider=provider)
        await _saved(crud)
        result = await _charge_off_session(module, "payments", dict(CHARGE), ADMIN)
        winner = crud.rows("transactions")[0]
        assert provider.gateway_calls == 0
        assert result["data"]["transaction_id"] == winner["id"]
        assert result["data"]["status"] == "processing"
        assert result["data"]["gateway_payment_id"] == "pi_winner"

    async def test_replay_of_requires_action_keeps_the_action_url(self, fake_crud):
        provider = _RowProvider(fake_crud, "requires_action")
        module, _ = _module(fake_crud, provider=provider)
        await _saved(fake_crud)
        first = await _charge_off_session(module, "payments", dict(CHARGE), ADMIN)
        second = await _charge_off_session(module, "payments", dict(CHARGE), ADMIN)
        assert len([c for c in provider.calls if c[0] == "charge"]) == 1
        assert first["data"]["action_url"] == "https://pay.example/recover"
        assert second["data"]["transaction_id"] == first["data"]["transaction_id"]
        assert second["data"]["status"] == "requires_action"
        assert second["data"]["gateway_payment_id"] == "pi_1"
        assert second["data"]["action_url"] == "https://pay.example/recover"
        assert "decline_code" not in second["data"]
        row = fake_crud.rows("transactions")[0]
        assert row["payment_meta"] == {"payment_method_id": 1, "action_url": "https://pay.example/recover"}

    async def test_the_gateways_own_action_url_is_kept_and_replayed(self, fake_crud):
        """A gateway that answers with its own page to authorize this very charge
        (Paystack's paused charge) gets no recovery checkout."""

        class _ActionUrlProvider(_RowProvider):
            async def charge_off_session(self, params):
                result = await super().charge_off_session(params)
                result["data"]["action_url"] = "https://gateway.example/authorize"
                return result

        provider = _ActionUrlProvider(fake_crud, "requires_action")
        module, _ = _module(fake_crud, provider=provider)
        await _saved(fake_crud)
        first = await _charge_off_session(module, "payments", dict(CHARGE), ADMIN)
        second = await _charge_off_session(module, "payments", dict(CHARGE), ADMIN)
        assert [c[0] for c in provider.calls] == ["charge"]
        assert first["data"]["action_url"] == second["data"]["action_url"] == "https://gateway.example/authorize"
        row = fake_crud.rows("transactions")[0]
        assert row["payment_meta"] == {"payment_method_id": 1, "action_url": "https://gateway.example/authorize"}

    async def test_replay_of_failed_keeps_the_decline_code(self, fake_crud):
        provider = _RowProvider(fake_crud, "failed", ipn_dump={"decline_code": "insufficient_funds"})
        module, _ = _module(fake_crud, provider=provider)
        await _saved(fake_crud)
        first = await _charge_off_session(module, "payments", dict(CHARGE), ADMIN)
        second = await _charge_off_session(module, "payments", dict(CHARGE), ADMIN)
        assert first["data"]["decline_code"] == "insufficient_funds"
        assert second["data"]["status"] == "failed"
        assert second["data"]["decline_code"] == "insufficient_funds"
        assert second["data"]["gateway_payment_id"] == "pi_1"
        assert "action_url" not in second["data"]

    async def test_replay_of_processing_has_no_decline_or_action(self, fake_crud):
        provider = _RowProvider(fake_crud, "processing", ipn_dump={"decline_code": "stale"})
        module, _ = _module(fake_crud, provider=provider)
        await _saved(fake_crud)
        await _charge_off_session(module, "payments", dict(CHARGE), ADMIN)
        second = await _charge_off_session(module, "payments", dict(CHARGE), ADMIN)
        assert "decline_code" not in second["data"]
        assert "action_url" not in second["data"]


class TestInitiateSaveFlag:
    async def test_save_flag_requires_consent(self, fake_crud):
        module, provider = _module(fake_crud, require_auth=False)
        params = {"user_id": "42", "amount": 1000, "currency": "USD", "name": "Pro", "type": "one_time",
                  "save_payment_method": True}
        with pytest.raises(KirakException) as ei:
            await _initiate_payment(module, "payments", params)
        assert ei.value.code == "CONSENT_REQUIRED"

    async def test_save_flag_on_a_provider_without_methods_is_501(self, fake_crud):
        module, _ = _module(fake_crud, provider=_PlainProvider(), require_auth=False)
        params = {"user_id": "42", "amount": 1000, "currency": "USD", "name": "Pro", "type": "one_time",
                  "save_payment_method": True, "consent": CONSENT}
        with pytest.raises(KirakException) as ei:
            await _initiate_payment(module, "payments", params)
        assert ei.value.status_code == 501

    @pytest.mark.parametrize("provider_class", ["RazorpayProvider", "StripeConnectProvider"])
    async def test_save_flag_on_a_provider_that_cannot_save_during_payment_is_501(self, fake_crud, provider_class):
        """These providers keep saved methods but a checkout of theirs cannot save
        one, so the flag must fail loudly instead of being silently dropped."""
        from kirak.payments.services.razorpay import RazorpayProvider
        from kirak.payments.services.stripe_connect import StripeConnectProvider
        cls = {"RazorpayProvider": RazorpayProvider, "StripeConnectProvider": StripeConnectProvider}[provider_class]
        provider = cls.__new__(cls)
        provider.initiate_payment = None  # must not be reached
        module, _ = _module(fake_crud, provider=provider, require_auth=False)
        params = {"user_id": "42", "amount": 1000, "currency": "USD", "name": "Pro", "type": "one_time",
                  "save_payment_method": True, "consent": CONSENT}
        with pytest.raises(KirakException) as ei:
            await _initiate_payment(module, "payments", params)
        assert ei.value.code == "NOT_SUPPORTED"
        assert ei.value.status_code == 501

    def test_only_stripe_and_square_save_during_payment(self):
        pytest.importorskip("square")
        from kirak.payments.services.razorpay import RazorpayProvider
        from kirak.payments.services.square import SquareProvider
        from kirak.payments.services.stripe import StripeProvider
        from kirak.payments.services.stripe_connect import StripeConnectProvider
        assert StripeProvider.SAVES_DURING_PAYMENT is True
        assert SquareProvider.SAVES_DURING_PAYMENT is True
        assert RazorpayProvider.SAVES_DURING_PAYMENT is False
        assert StripeConnectProvider.SAVES_DURING_PAYMENT is False

    async def test_save_flag_passes_consent_to_the_provider(self, fake_crud):
        module, provider = _module(fake_crud, require_auth=False)
        params = {"user_id": "42", "amount": 1000, "currency": "USD", "name": "Pro", "type": "one_time",
                  "save_payment_method": True, "consent": CONSENT}
        await _initiate_payment(module, "payments", params)
        assert provider.calls[0][1]["consent"]["text_version"] == "v1"

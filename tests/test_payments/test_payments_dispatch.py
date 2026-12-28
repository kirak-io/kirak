"""Payments operations run through dispatch, so each has before_<op> and after_<op> hooks."""
from types import SimpleNamespace

import pytest

from kirak.core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException, PermissionDenied
from kirak.core.manifest import PaymentsManifest
from kirak.payments.payments import Payments
from kirak.payments.providers.base import PaymentProvider
from tests.test_payments.conftest import FakeCrud
from kirak.payments.providers.capabilities import (
    SupportsCancelSubscription, SupportsDisputes, SupportsPause, SupportsSubscriptionLifecycle,
)

# Its stand-in providers answer with placeholder data: these tests are about the dispatch, not the answer
pytestmark = pytest.mark.stub_answers


PAYMENT = {"user_id": "1", "amount": 1000, "currency": "USD", "name": "Pro", "type": "one_time"}


class _Provider(PaymentProvider, SupportsSubscriptionLifecycle, SupportsPause, SupportsDisputes):
    """A real PaymentProvider (instance "main"), so the operations' row lookups
    (_payment_row) run as they do for every provider; set .payments before use."""

    def __init__(self):
        super().__init__({"name": "main"})
        self.calls = []

    async def handle_webhook(self, params):
        return create_success_response(data={})

    async def initiate_payment(self, params):
        self.calls.append(("initiate_payment", dict(params)))
        return create_success_response(data={"url": "https://pay.example/1"})

    async def verify_payment(self, params):
        self.calls.append(("verify_payment", dict(params)))
        return create_success_response(data={"status": "paid"})

    async def refund_payment(self, params):
        self.calls.append(("refund_payment", dict(params)))
        return create_success_response(data={"refund_id": "re_1"})

    async def get_billing_portal(self, params):
        self.calls.append(("get_billing_portal", dict(params)))
        return create_success_response(data={"url": "https://portal.example"})

    async def cancel_subscription(self, params):
        self.calls.append(("cancel_subscription", dict(params)))
        return create_success_response(data={"status": "cancelled"})

    async def update_subscription(self, params):
        self.calls.append(("update_subscription", dict(params)))
        return create_success_response(data={})

    async def pause_subscription(self, params):
        self.calls.append(("pause_subscription", dict(params)))
        return create_success_response(data={})

    async def resume_subscription(self, params):
        self.calls.append(("resume_subscription", dict(params)))
        return create_success_response(data={})

    async def get_dispute(self, params):
        self.calls.append(("get_dispute", dict(params)))
        return create_success_response(data={"dispute_id": params.get("dispute_id")})

    async def submit_dispute_evidence(self, params):
        self.calls.append(("submit_dispute_evidence", dict(params)))
        return create_success_response(data={})


def _module():
    """require_auth=False: these tests are about hooks firing, not authorization (that is
    test_authorize.py's and TestVerifyPaymentOwnership's job below) -- without this, every call here
    would be refused outright, since a fresh Payments() call with no request and no user
    context set resolves to an unauthenticated guest (Option B)."""
    manifest = PaymentsManifest(require_auth=False)
    instance = SimpleNamespace(manifest=SimpleNamespace(payments=manifest))
    module = Payments(kirak=FakeCrud(), kirak_instance=instance)
    provider = _Provider()
    provider.payments = module
    module._get_provider = lambda name=None: provider
    return module, provider


OPERATIONS = [
    ("initiate_payment", PAYMENT),
    ("verify_payment", {"payment_id": "p1"}),
    ("refund_payment", {"payment_id": "p1"}),
    ("get_billing_portal", {"user_id": "1"}),
    ("cancel_subscription", {"subscription_id": "sub_1"}),
    ("update_subscription", {"subscription_id": "sub_1", "new_plan_id": "p2"}),
    ("pause_subscription", {"subscription_id": "sub_1"}),
    ("resume_subscription", {"subscription_id": "sub_1"}),
    ("get_dispute", {"dispute_id": "dp_1"}),
    ("submit_dispute_evidence", {"dispute_id": "dp_1", "evidence": {}}),
]


@pytest.mark.parametrize("op,params", OPERATIONS)
async def test_before_and_after_hooks_fire_in_order(op, params):
    module, _ = _module()
    fired = []

    def make(name):
        async def hook(payload):
            fired.append(name)
            return payload
        return hook

    module.hooks["payments"] = {f"before_{op}": [make(f"before_{op}")], f"after_{op}": [make(f"after_{op}")]}
    with as_system():
        await getattr(module, op)(dict(params))
    assert fired == [f"before_{op}", f"after_{op}"]


async def test_before_hook_can_change_the_params():
    module, provider = _module()

    async def cap_amount(payload):
        payload["amount"] = 500
        return payload

    module.hooks["payments"] = {"before_initiate_payment": [cap_amount]}
    await module.initiate_payment(dict(PAYMENT))
    assert provider.calls[0][1]["amount"] == 500


async def test_after_hook_can_change_the_result():
    module, _ = _module()

    async def tag(result):
        result["data"]["tagged"] = True
        return result

    module.hooks["payments"] = {"after_initiate_payment": [tag]}
    result = await module.initiate_payment(dict(PAYMENT))
    assert result["data"]["tagged"] is True


async def test_a_sync_before_hook_can_block_the_payment():
    module, provider = _module()

    def deny(payload):
        raise KirakException("out of stock", code="OUT_OF_STOCK", status_code=409)

    module.hooks["payments"] = {"before_initiate_payment": [deny]}
    with pytest.raises(KirakException) as ei:
        await module.initiate_payment(dict(PAYMENT))
    assert ei.value.code == "OUT_OF_STOCK"
    assert provider.calls == []


async def test_an_async_before_hook_can_block_the_payment():
    """A price hook that awaits a catalog read refuses the payment; the client's price is never charged."""
    module, provider = _module()

    async def deny(payload):
        raise KirakException("out of stock", code="OUT_OF_STOCK", status_code=409)

    module.hooks["payments"] = {"before_initiate_payment": [deny]}
    with pytest.raises(KirakException) as ei:
        await module.initiate_payment(dict(PAYMENT))
    assert ei.value.code == "OUT_OF_STOCK"
    assert provider.calls == []


@pytest.mark.parametrize("op", [
    "initiate_payment", "verify_payment", "refund_payment", "get_billing_portal",
    "cancel_subscription", "update_subscription", "pause_subscription", "resume_subscription",
    "get_dispute", "submit_dispute_evidence",
])
async def test_missing_params_is_a_400(op):
    module, _ = _module()
    with pytest.raises(KirakException) as ei:
        await getattr(module, op)(None)
    assert ei.value.code == "MISSING_PARAMS"
    assert ei.value.status_code == 400


async def test_invalid_payment_params_is_a_400():
    module, provider = _module()
    with pytest.raises(KirakException) as ei:
        await module.initiate_payment({"user_id": "1"})
    assert ei.value.code == "VALIDATION_ERROR"  # the catalog spec check (OPS-VAL)
    assert provider.calls == []


# ---------------------------------------------------------------- verify_payment ownership
# Tested by calling the operation function directly (bypassing dispatch's own auth
# resolution) since the whole point is to control current_user precisely per case;
# test_authorize.py does the same for authorize() itself.

class _FakeTxKirak:
    def __init__(self, rows):
        self.rows = rows
        self.fetch_calls = []

    async def fetch(self, model, where=None, **options):
        params = {**(where or {}), **options}
        self.fetch_calls.append((model, dict(params)))
        where = {k: v for k, v in params.items() if k != "limit"}
        matches = [r for r in self.rows if all(r.get(k) == v for k, v in where.items())]
        return {"data": matches[:params.get("limit", len(matches))]}


def _verify_module(require_auth=True, rows=None):
    from kirak.payments.operations.verify_payment import _verify_payment
    manifest = PaymentsManifest(require_auth=require_auth)
    instance = SimpleNamespace(manifest=SimpleNamespace(payments=manifest))
    module = Payments(kirak_instance=instance)
    module._kirak = _FakeTxKirak(rows or [])
    provider = _Provider()
    provider.payments = module
    module._get_provider = lambda name=None: provider
    return module, provider, _verify_payment


class TestVerifyPaymentOwnership:
    async def test_owner_may_verify_their_own_payment(self):
        module, provider, verify = _verify_module(rows=[{"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "transaction_id": "p1", "user_id": "42", "payment_service": "main"}])
        await verify(module, "payments", {"payment_id": "p1"}, {"role": "user", "user_id": "42"})
        assert len(provider.calls) == 1

    async def test_a_different_user_is_refused(self):
        module, provider, verify = _verify_module(rows=[{"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "transaction_id": "p1", "user_id": "42", "payment_service": "main"}])
        with pytest.raises(PermissionDenied):
            await verify(module, "payments", {"payment_id": "p1"}, {"role": "user", "user_id": "99"})
        assert provider.calls == []

    async def test_a_row_of_another_instance_does_not_grant_access(self):
        """The caller owns "p1" on another provider instance; this instance's payment
        with the same id is not theirs."""
        module, provider, verify = _verify_module(
            rows=[{"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "transaction_id": "p1", "user_id": "42", "payment_service": "other"}],
        )
        with pytest.raises(PermissionDenied):
            await verify(module, "payments", {"payment_id": "p1"}, {"role": "user", "user_id": "42"})
        assert provider.calls == []

    async def test_admin_does_not_need_a_matching_row(self):
        module, provider, verify = _verify_module(rows=[])
        await verify(module, "payments", {"payment_id": "p1"}, {"role": "admin", "user_id": "1"})
        assert len(provider.calls) == 1

    async def test_no_matching_transaction_is_refused_for_a_plain_user(self):
        """A bad payment_id, or one the provider cannot place (its _payment_row finds no row)."""
        module, provider, verify = _verify_module(rows=[])
        with pytest.raises(PermissionDenied):
            await verify(module, "payments", {"payment_id": "sq_payment_1"}, {"role": "user", "user_id": "42"})
        assert provider.calls == []

    async def test_require_auth_off_verifies_without_an_owner_check(self):
        module, provider, verify = _verify_module(require_auth=False, rows=[])
        await verify(module, "payments", {"payment_id": "p1"}, {"role": "user", "user_id": "99"})
        assert len(provider.calls) == 1

    async def test_every_provider_answers_with_the_rows_keys(self):
        """The row's id, status, amount and currency next to the gateway's own answer."""
        row = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "transaction_id": "p1", "user_id": "42", "payment_service": "main",
               "payment_status": "completed", "amount": 2999, "currency": "USD"}
        module, provider, verify = _verify_module(rows=[row])
        result = await verify(module, "payments", {"payment_id": "p1"}, {"role": "user", "user_id": "42"})
        data = result["data"]
        assert (data["transaction_id"], data["payment_status"], data["amount"], data["currency"]) == (
            "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "completed", 2999, "USD",
        )
        assert (data["status"], data["gateway_status"]) == ("completed", "paid")

    async def test_missing_payment_id_is_a_400(self):
        module, provider, verify = _verify_module()
        with pytest.raises(KirakException) as ei:
            await verify(module, "payments", {"provider": "stripe"}, {"role": "admin", "user_id": "1"})
        assert ei.value.code == "MISSING_PAYMENT_ID"
        assert provider.calls == []

    async def test_the_lookup_runs_as_the_caller_and_restores_the_context(self):
        """The ownership fetch runs as the caller (transactions lets a user read their own
        rows), never as system, and leaves the caller's context as it found it."""
        from kirak.core.context import get_user_context, set_user_context

        seen = []

        class _RecordingKirak(_FakeTxKirak):
            async def fetch(self, model, where=None, **options):
                params = {**(where or {}), **options}
                seen.append(get_user_context())
                return await super().fetch(model, where, **options)

        module, provider, verify = _verify_module(rows=[{"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "transaction_id": "p1", "user_id": "42", "payment_service": "main"}])
        module._kirak = _RecordingKirak([{"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "transaction_id": "p1", "user_id": "42", "payment_service": "main"}])
        set_user_context({"role": "user", "user_id": "42"})
        try:
            await verify(module, "payments", {"payment_id": "p1"}, {"role": "user", "user_id": "42"})
        finally:
            caller_after = get_user_context()
            set_user_context(None)
        assert seen[0] == {"role": "user", "user_id": "42"}
        assert caller_after == {"role": "user", "user_id": "42"}

    @pytest.mark.parametrize("caller, allowed", [("42", True), ("99", False)])
    async def test_an_id_the_provider_places_is_read_back_as_the_caller(self, caller, allowed):
        """A Checkout Session or order id is not the row's transaction_id; the
        provider places the row, and ownership is still decided by a read as the caller."""
        from kirak.core.context import get_user_context

        row = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "transaction_id": "pi_1", "user_id": "42", "payment_service": "main"}
        module, provider, verify = _verify_module(rows=[row])
        seen = []
        fetch = module._kirak.fetch

        async def recording_fetch(model, where=None, **options):
            params = {**(where or {}), **options}
            seen.append((dict(params), get_user_context()))
            return await fetch(model, where, **options)

        async def placed(payment_id):
            return row if payment_id == "cs_1" else None

        module._kirak.fetch = recording_fetch
        provider._payment_row = placed
        user = {"role": "user", "user_id": caller}

        if allowed:
            await verify(module, "payments", {"payment_id": "cs_1"}, user)
        else:
            with pytest.raises(PermissionDenied):
                await verify(module, "payments", {"payment_id": "cs_1"}, user)

        assert ({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "limit": 1}, user) in seen
        assert len(provider.calls) == (1 if allowed else 0)


# ------------------------------------------------------- subscription lifecycle/pause ownership
# Same shape as TestVerifyPaymentOwnership above: cancel/update/pause/resume take a
# subscription_id, never a trustworthy user_id, so ownership is resolved from the
# subscriptions row, not a request-supplied claim. Tested by calling the operation
# function directly, same reason as TestVerifyPaymentOwnership.

class _FakeSubKirak:
    def __init__(self, rows):
        self.rows = rows
        self.fetch_calls = []

    async def fetch(self, model, where=None, **options):
        params = {**(where or {}), **options}
        self.fetch_calls.append((model, dict(params)))
        matches = [
            r for r in self.rows if r.get("subscription_id") == params.get("subscription_id")
            and r.get("payment_service") == params.get("payment_service")
        ]
        return {"data": matches[:params.get("limit", len(matches))]}


def _subscription_module(require_auth=True, rows=None):
    manifest = PaymentsManifest(require_auth=require_auth)
    instance = SimpleNamespace(manifest=SimpleNamespace(payments=manifest))
    module = Payments(kirak_instance=instance)
    module._kirak = _FakeSubKirak(rows or [])
    provider = _Provider()
    module._get_provider = lambda name=None: provider
    return module, provider


SUBSCRIPTION_OPS = {
    "cancel_subscription": {},
    "update_subscription": {"new_plan_id": "p2"},
    "pause_subscription": {},
    "resume_subscription": {},
}


def _subscription_op(name):
    from kirak.payments.operations import capabilities
    return getattr(capabilities, f"_{name}")


@pytest.mark.parametrize("op_name,extra", list(SUBSCRIPTION_OPS.items()))
class TestSubscriptionOwnership:
    async def test_owner_may_act_on_their_own_subscription(self, op_name, extra):
        module, provider = _subscription_module(rows=[{"subscription_id": "sub_1", "user_id": "42", "payment_service": "main"}])
        op = _subscription_op(op_name)
        await op(module, "payments", {"subscription_id": "sub_1", **extra}, {"role": "user", "user_id": "42"})
        assert len(provider.calls) == 1

    async def test_a_different_user_is_refused(self, op_name, extra):
        module, provider = _subscription_module(rows=[{"subscription_id": "sub_1", "user_id": "42", "payment_service": "main"}])
        op = _subscription_op(op_name)
        with pytest.raises(PermissionDenied):
            await op(module, "payments", {"subscription_id": "sub_1", **extra}, {"role": "user", "user_id": "99"})
        assert provider.calls == []

    async def test_a_subscription_of_another_instance_does_not_grant_access(self, op_name, extra):
        module, provider = _subscription_module(
            rows=[{"subscription_id": "sub_1", "user_id": "42", "payment_service": "other"}],
        )
        op = _subscription_op(op_name)
        with pytest.raises(PermissionDenied):
            await op(module, "payments", {"subscription_id": "sub_1", **extra}, {"role": "user", "user_id": "42"})
        assert provider.calls == []

    async def test_admin_does_not_need_a_matching_row(self, op_name, extra):
        module, provider = _subscription_module(rows=[])
        op = _subscription_op(op_name)
        await op(module, "payments", {"subscription_id": "sub_1", **extra}, {"role": "admin", "user_id": "1"})
        assert len(provider.calls) == 1
        assert module._kirak.fetch_calls == []  # short-circuited before the lookup

    async def test_no_matching_subscription_is_refused_for_a_plain_user(self, op_name, extra):
        module, provider = _subscription_module(rows=[])
        op = _subscription_op(op_name)
        with pytest.raises(PermissionDenied):
            await op(module, "payments", {"subscription_id": "sub_1", **extra}, {"role": "user", "user_id": "42"})
        assert provider.calls == []

    async def test_require_auth_off_does_not_open_subscriptions_to_other_users(self, op_name, extra):
        """Subscription changes are owner operations, so require_auth: false does not
        admit a user who does not own the subscription."""
        module, provider = _subscription_module(
            require_auth=False, rows=[{"subscription_id": "sub_1", "user_id": "42", "payment_service": "main"}],
        )
        op = _subscription_op(op_name)
        with pytest.raises(PermissionDenied):
            await op(module, "payments", {"subscription_id": "sub_1", **extra}, {"role": "user", "user_id": "99"})
        assert provider.calls == []

    async def test_missing_subscription_id_is_a_400(self, op_name, extra):
        module, provider = _subscription_module()
        op = _subscription_op(op_name)
        with pytest.raises(KirakException) as ei:
            await op(module, "payments", dict(extra, provider="stripe"), {"role": "admin", "user_id": "1"})
        assert ei.value.code == "MISSING_SUBSCRIPTION_ID"
        assert provider.calls == []


# ------------------------------------------------------------- capability not-supported

class _NoCapabilityProvider:
    def __init__(self):
        self.calls = []


class TestCapabilityNotSupported:
    async def test_cancel_subscription_is_501_when_the_provider_lacks_the_mixin(self):
        module, _ = _subscription_module()
        module._get_provider = lambda name=None: _NoCapabilityProvider()
        op = _subscription_op("cancel_subscription")
        with pytest.raises(KirakException) as ei:
            await op(module, "payments", {"subscription_id": "sub_1"}, {"role": "admin", "user_id": "1"})
        assert ei.value.code == "NOT_SUPPORTED"
        assert ei.value.status_code == 501

    async def test_get_dispute_is_501_when_the_provider_lacks_the_mixin(self):
        from kirak.payments.operations.capabilities import _get_dispute
        module, provider = _module()
        module._get_provider = lambda name=None: _NoCapabilityProvider()
        with pytest.raises(KirakException) as ei:
            await _get_dispute(module, "payments", {"dispute_id": "dp_1"}, {"role": "admin", "user_id": "1"})
        assert ei.value.code == "NOT_SUPPORTED"
        assert ei.value.status_code == 501


# ------------------------------------------------------- granular subscription mixins

class _CancelOnlyProvider(SupportsCancelSubscription):
    """Some gateways (Paystack, Flutterwave, Omise) can cancel but not change plan."""

    def __init__(self):
        self.calls = []

    async def cancel_subscription(self, params):
        self.calls.append(("cancel_subscription", dict(params)))
        return create_success_response(data={"status": "cancelled"})


class TestGranularSubscriptionMixins:
    async def test_cancel_only_provider_can_cancel_but_update_is_501(self):
        module, provider = _subscription_module(rows=[{"subscription_id": "sub_1", "user_id": "42", "payment_service": "main"}])
        provider = _CancelOnlyProvider()
        module._get_provider = lambda name=None: provider
        cancel = _subscription_op("cancel_subscription")
        update = _subscription_op("update_subscription")

        result = await cancel(module, "payments", {"subscription_id": "sub_1"}, {"role": "admin", "user_id": "1"})
        assert result["data"]["status"] == "cancelled"

        with pytest.raises(KirakException) as ei:
            await update(
                module, "payments", {"subscription_id": "sub_1", "new_plan_id": "p2"}, {"role": "admin", "user_id": "1"}
            )
        assert ei.value.code == "NOT_SUPPORTED"
        assert ei.value.status_code == 501


# ---------------------------------------------------------- subscriptions capability flag

class TestSubscriptionsCapabilityFlag:
    async def test_subscription_type_is_501_when_the_flag_is_false(self):
        """e.g. Stripe Connect: checkout is payment-mode only."""
        from kirak.payments.operations.initiate_payment import _initiate_payment

        module, provider = _module()
        provider.SUPPORTS_SUBSCRIPTIONS = False
        with pytest.raises(KirakException) as ei:
            await _initiate_payment(
                module, "payments", dict(PAYMENT, type="subscription"), {"role": "admin", "user_id": "1"}
            )
        assert ei.value.code == "NOT_SUPPORTED"
        assert ei.value.status_code == 501
        assert provider.calls == []

    async def test_subscription_type_still_works_when_the_flag_is_not_set(self):
        """A provider that never declares SUPPORTS_SUBSCRIPTIONS (duck-typed, not a
        PaymentProvider subclass) defaults to supporting subscriptions."""
        from kirak.payments.operations.initiate_payment import _initiate_payment

        module, provider = _module()
        result = await _initiate_payment(
            module, "payments", dict(PAYMENT, type="subscription"), {"role": "admin", "user_id": "1"}
        )
        assert result["data"]["url"] == "https://pay.example/1"
        assert provider.calls[0][0] == "initiate_payment"


# ---------------------------------------------------------------- Stripe Connect hooks

class _ConnectProvider(_Provider):
    async def create_merchant_account(self, params):
        self.calls.append(("create_merchant_account", dict(params)))
        return create_success_response(data={})

    async def create_onboarding_link(self, params):
        self.calls.append(("create_onboarding_link", dict(params)))
        return create_success_response(data={})

    async def get_account_status(self, params):
        self.calls.append(("get_account_status", dict(params)))
        return create_success_response(data={})

    async def update_merchant_fee(self, params):
        self.calls.append(("update_merchant_fee", dict(params)))
        return create_success_response(data={})


CONNECT_OPERATIONS = [
    ("onboard_merchant", {"user_id": "1", "email": "m@example.com"}),
    ("create_onboarding_link", {"user_id": "1"}),
    ("get_merchant_status", {"user_id": "1"}),
    ("connect_checkout", dict(PAYMENT, merchant_user_id="7")),
    ("update_merchant_fee", {"user_id": "1", "platform_fee_percent": 5}),
]


@pytest.mark.parametrize("op,params", CONNECT_OPERATIONS)
async def test_connect_operations_fire_before_and_after_hooks(op, params):
    module, _ = _module()  # require_auth=False -- these tests are about hooks, not auth
    provider = _ConnectProvider()
    module._get_connect_provider = lambda p: provider
    fired = []

    def make(name):
        async def hook(payload):
            fired.append(name)
            return payload
        return hook

    module.hooks["payments"] = {f"before_{op}": [make(f"before_{op}")], f"after_{op}": [make(f"after_{op}")]}
    with as_system():
        await getattr(module, op)(dict(params))
    assert fired == [f"before_{op}", f"after_{op}"]


@pytest.mark.parametrize("op", [o for o, _ in CONNECT_OPERATIONS])
async def test_connect_missing_params_is_a_400(op):
    module, _ = _module()
    module._get_connect_provider = lambda p: _ConnectProvider()
    with pytest.raises(KirakException) as ei:
        await getattr(module, op)(None)
    assert ei.value.code == "MISSING_PARAMS"


async def test_connect_checkout_invalid_params_is_a_400():
    """Regression: connect_checkout used to call the Connect provider's
    initiate_payment directly, skipping validate_payment_params -- a missing amount/
    name/user_id surfaced as a raw KeyError -> opaque 500 instead of a clean 400."""
    module, _ = _module()
    provider = _ConnectProvider()
    module._get_connect_provider = lambda p: provider
    with pytest.raises(KirakException) as ei:
        await module.connect_checkout({"merchant_user_id": "7"})
    assert ei.value.code == "VALIDATION_ERROR"  # the catalog spec check (OPS-VAL)
    assert provider.calls == []

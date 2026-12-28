"""Caller authorization inside the payments operations, exercised through dispatch."""
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from kirak.core.context import set_request_context, set_user_context
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import AuthenticationError, PermissionDenied
from kirak.core.manifest import PaymentsManifest
from kirak.payments.payments import Payments
from kirak.payments.providers.base import PaymentProvider
from kirak.payments.providers.capabilities import SupportsDisputes
from tests.test_payments.conftest import FakeCrud

# Its stand-in providers answer with placeholder data: these tests are about the dispatch, not the answer
pytestmark = pytest.mark.stub_answers


PAYMENT = {"user_id": "42", "amount": 1000, "currency": "USD", "name": "Pro", "type": "one_time"}


class _Provider(PaymentProvider, SupportsDisputes):
    """A real PaymentProvider, so the operations' row lookups (_payment_row) run as
    they do for every provider; set .payments before use."""

    def __init__(self):
        super().__init__({"name": "main"})
        self.calls = []

    async def handle_webhook(self, params):
        return self._ok("handle_webhook", params)

    def _ok(self, name, params):
        self.calls.append((name, dict(params)))
        return create_success_response(data={})

    async def initiate_payment(self, params):
        return self._ok("initiate_payment", params)

    async def verify_payment(self, params):
        return self._ok("verify_payment", params)

    async def refund_payment(self, params):
        return self._ok("refund_payment", params)

    async def get_billing_portal(self, params):
        return self._ok("get_billing_portal", params)

    async def create_merchant_account(self, params):
        return self._ok("create_merchant_account", params)

    async def create_onboarding_link(self, params):
        return self._ok("create_onboarding_link", params)

    async def get_account_status(self, params):
        return self._ok("get_account_status", params)

    async def update_merchant_fee(self, params):
        return self._ok("update_merchant_fee", params)

    async def get_dispute(self, params):
        return self._ok("get_dispute", params)

    async def submit_dispute_evidence(self, params):
        return self._ok("submit_dispute_evidence", params)


def _module(require_auth=True):
    manifest = PaymentsManifest(require_auth=require_auth)
    instance = SimpleNamespace(manifest=SimpleNamespace(payments=manifest))
    module = Payments(kirak=FakeCrud(), kirak_instance=instance)
    provider = _Provider()
    provider.payments = module
    module._get_provider = lambda name=None: provider
    module._get_connect_provider = lambda params: provider
    return module, provider


@contextmanager
def _http_caller(role, user_id=None):
    """Make dispatch see an HTTP request from a caller with this identity."""
    identity = {"role": role, "token": None, "status_code": 200}
    if user_id is not None:
        identity["user_id"] = user_id

    def fake_get_auth_dependency(auth):
        async def dependency(model_name=None, request_or_payload=None):
            return identity
        return dependency

    set_request_context(SimpleNamespace(headers={}))
    try:
        with patch("kirak.auth.operations.get_current_user.get_auth_dependency", fake_get_auth_dependency):
            yield
    finally:
        set_request_context(None)
        set_user_context(None)


@pytest.fixture(autouse=True)
def _clean_context():
    set_request_context(None)
    set_user_context(None)
    yield
    set_request_context(None)
    set_user_context(None)


class TestInitiatePayment:
    async def test_in_process_call_with_no_identity_is_refused(self):
        """O1 resolved as Option B: in-process code with no user context set comes in as
        a guest via dispatch's own fallback, and is refused like any other guest -- there
        is no special exception for "no HTTP request"."""
        module, provider = _module()
        with pytest.raises(AuthenticationError):
            await module.initiate_payment(dict(PAYMENT, user_id="99"))
        assert provider.calls == []

    async def test_in_process_call_with_a_system_context_is_trusted(self):
        module, provider = _module()
        set_user_context({"role": "system", "user_id": None, "token": None})
        try:
            await module.initiate_payment(dict(PAYMENT, user_id="99"))
        finally:
            set_user_context(None)
        assert len(provider.calls) == 1

    async def test_guest_http_request_is_401(self):
        module, provider = _module()
        with _http_caller("guest"):
            with pytest.raises(AuthenticationError):
                await module.initiate_payment(dict(PAYMENT))
        assert provider.calls == []

    async def test_user_may_pay_for_themselves(self):
        module, provider = _module()
        with _http_caller("user", "42"):
            await module.initiate_payment(dict(PAYMENT))
        assert len(provider.calls) == 1

    async def test_user_may_not_pay_for_someone_else(self):
        module, provider = _module()
        with _http_caller("user", "42"):
            with pytest.raises(PermissionDenied):
                await module.initiate_payment(dict(PAYMENT, user_id="99"))
        assert provider.calls == []

    async def test_admin_may_pay_for_someone_else(self):
        module, provider = _module()
        with _http_caller("admin", "1"):
            await module.initiate_payment(dict(PAYMENT, user_id="99"))
        assert len(provider.calls) == 1

    async def test_require_auth_off_skips_the_check(self):
        module, provider = _module(require_auth=False)
        with _http_caller("guest"):
            await module.initiate_payment(dict(PAYMENT))
        assert len(provider.calls) == 1


class TestRefundVerifyPortal:
    async def test_refund_is_admin_only(self):
        module, provider = _module()
        with _http_caller("user", "42"):
            with pytest.raises(PermissionDenied):
                await module.refund_payment({"payment_id": "p1"})
        with _http_caller("admin", "1"):
            await module.refund_payment({"payment_id": "p1"})
        assert len(provider.calls) == 1

    # verify_payment's authorization (ownership resolved from the transactions row, not a
    # request-supplied user_id) needs a fake _kirak with a transactions
    # table, which this file's _module() does not build (kirak=None). Its tests
    # live next to the operation itself: see
    # tests/test_payments/test_payments_dispatch.py::TestVerifyPaymentOwnership.

    async def test_portal_needs_the_callers_own_user_id(self):
        module, provider = _module()
        with _http_caller("user", "42"):
            await module.get_billing_portal({"user_id": "42"})
            with pytest.raises(PermissionDenied):
                await module.get_billing_portal({"user_id": "99"})
        assert len(provider.calls) == 1


class TestDisputes:
    """Disputes are admin/system only, same reasoning as refund_payment: a chargeback
    is filed with the customer's bank, not through Kirak -- responding to one is a
    backend/merchant action, not customer self-service."""

    async def test_get_dispute_is_admin_only(self):
        module, provider = _module()
        with _http_caller("user", "42"):
            with pytest.raises(PermissionDenied):
                await module.get_dispute({"dispute_id": "dp_1"})
        with _http_caller("admin", "1"):
            await module.get_dispute({"dispute_id": "dp_1"})
        assert len(provider.calls) == 1

    async def test_submit_dispute_evidence_is_admin_only(self):
        module, provider = _module()
        with _http_caller("user", "42"):
            with pytest.raises(PermissionDenied):
                await module.submit_dispute_evidence({"dispute_id": "dp_1", "evidence": {}})
        with _http_caller("system"):
            await module.submit_dispute_evidence({"dispute_id": "dp_1", "evidence": {}})
        assert len(provider.calls) == 1


class TestConnect:
    async def test_merchant_fee_is_admin_only_even_for_your_own_id(self):
        module, provider = _module()
        with _http_caller("user", "99"):
            with pytest.raises(PermissionDenied):
                await module.update_merchant_fee({"user_id": "99", "platform_fee_percent": 5})
        with _http_caller("system"):
            await module.update_merchant_fee({"user_id": "99", "platform_fee_percent": 5})
        assert len(provider.calls) == 1

    async def test_onboarding_link_by_stripe_account_id_is_admin_only(self):
        module, provider = _module()
        params = {"user_id": "42", "stripe_account_id": "acct_victim"}
        with _http_caller("user", "42"):
            with pytest.raises(PermissionDenied):
                await module.create_onboarding_link(dict(params))
        with _http_caller("admin", "1"):
            await module.create_onboarding_link(dict(params))
        assert provider.calls[0][1]["stripe_account_id"] == "acct_victim"

    async def test_onboarding_link_by_own_user_id_is_allowed(self):
        module, provider = _module()
        with _http_caller("user", "42"):
            await module.create_onboarding_link({"user_id": "42"})
        assert len(provider.calls) == 1

    async def test_account_status_by_stripe_account_id_is_admin_only(self):
        module, provider = _module()
        with _http_caller("user", "42"):
            with pytest.raises(PermissionDenied):
                await module.get_merchant_status({"user_id": "42", "stripe_account_id": "acct_victim"})
            await module.get_merchant_status({"user_id": "42", "stripe_account_id": None})
        assert len(provider.calls) == 1

    async def test_connect_checkout_needs_the_callers_own_user_id(self):
        module, provider = _module()
        with _http_caller("user", "42"):
            await module.connect_checkout(dict(PAYMENT, merchant_user_id="7"))
            with pytest.raises(PermissionDenied):
                await module.connect_checkout(dict(PAYMENT, user_id="99", merchant_user_id="7"))
        assert len(provider.calls) == 1

    async def test_a_limited_caller_cannot_set_a_platform_fee(self):
        module, provider = _module()
        with _http_caller("user", "42"):
            await module.onboard_merchant({"user_id": "42", "email": "m@example.com", "platform_fee_percent": 5})
        assert "platform_fee_percent" not in provider.calls[0][1]

    async def test_an_admin_can_set_a_platform_fee(self):
        module, provider = _module()
        with _http_caller("admin", "1"):
            await module.onboard_merchant({"user_id": "42", "email": "m@example.com", "platform_fee_percent": 5})
        assert provider.calls[0][1]["platform_fee_percent"] == 5

    async def test_an_omitted_platform_fee_stays_omitted(self):
        module, provider = _module()
        with _http_caller("user", "42"):
            await module.onboard_merchant({"user_id": "42", "email": "m@example.com"})
        assert "platform_fee_percent" not in provider.calls[0][1]

    async def test_in_process_onboarding_requires_a_system_context(self):
        """Matches TestInitiatePayment: in-process code needs an explicit system context;
        it is not trusted just because there is no HTTP request (Option B)."""
        module, provider = _module()
        with pytest.raises(AuthenticationError):
            await module.onboard_merchant({"user_id": "42", "email": "m@example.com", "platform_fee_percent": 5})
        assert provider.calls == []

    async def test_in_process_onboarding_with_a_system_context_keeps_the_platform_fee(self):
        module, provider = _module()
        set_user_context({"role": "system", "user_id": None, "token": None})
        try:
            await module.onboard_merchant({"user_id": "42", "email": "m@example.com", "platform_fee_percent": 5})
        finally:
            set_user_context(None)
        assert provider.calls[0][1]["platform_fee_percent"] == 5


class TestRequireAuthOffKeepsAdminOperationsProtected:
    """require_auth: false only admits guests to checkout. Owner and
    admin operations are refused to guests and to other users whatever the setting."""

    async def test_refund_is_refused_to_a_guest(self):
        module, provider = _module(require_auth=False)
        with _http_caller("guest"), pytest.raises(AuthenticationError):
            await module.refund_payment({"payment_id": "p1"})
        assert provider.calls == []

    async def test_dispute_operations_are_refused_to_a_guest(self):
        module, provider = _module(require_auth=False)
        with _http_caller("guest"):
            with pytest.raises(AuthenticationError):
                await module.get_dispute({"dispute_id": "dp_1"})
            with pytest.raises(AuthenticationError):
                await module.submit_dispute_evidence({"dispute_id": "dp_1", "evidence": {}})
        assert provider.calls == []

    async def test_merchant_fee_is_refused_to_a_guest(self):
        module, provider = _module(require_auth=False)
        with _http_caller("guest"), pytest.raises(AuthenticationError):
            await module.update_merchant_fee({"user_id": "42", "platform_fee_percent": 5})
        assert provider.calls == []

    async def test_admin_still_runs_admin_operations(self):
        module, provider = _module(require_auth=False)
        with _http_caller("admin", "1"):
            await module.refund_payment({"payment_id": "p1"})
        assert len(provider.calls) == 1

    async def test_portal_is_refused_to_a_guest(self):
        module, provider = _module(require_auth=False)
        with _http_caller("guest"), pytest.raises(AuthenticationError):
            await module.get_billing_portal({"user_id": "42"})
        assert provider.calls == []

    async def test_portal_is_refused_for_another_user(self):
        module, provider = _module(require_auth=False)
        with _http_caller("user", "42"), pytest.raises(PermissionDenied):
            await module.get_billing_portal({"user_id": "99"})
        assert provider.calls == []

    async def test_guest_connect_checkout_is_still_allowed(self):
        module, provider = _module(require_auth=False)
        with _http_caller("guest"):
            await module.connect_checkout(dict(PAYMENT, merchant_user_id="7"))
        assert len(provider.calls) == 1

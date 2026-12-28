"""Regression tests: connect_checkout must resolve the MERCHANT's account, not
the paying customer's own account.

Also covers StripeConnectProvider's public-method calling convention: every
public method must raise KirakException on failure and return
create_success_response(data=...) on success (design Sec 4.2).
"""
import hashlib
import hmac
import json
import time
from unittest.mock import AsyncMock

import pytest

from kirak.core.exceptions import KirakException
from tests.test_payments.conftest import fake_stripe, stripe_refusal, with_refunds_table

CONNECT_WEBHOOK_SECRET = "whsec_connect_test"


def connect_signed(payload: bytes, secret: str) -> str:
    timestamp = int(time.time())
    digest = hmac.new(secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


def connect_event(event: dict, secret: str = CONNECT_WEBHOOK_SECRET) -> tuple:
    payload = json.dumps(event).encode()
    return payload, connect_signed(payload, secret)


class _FakeKirakEngine:
    def __init__(self, merchant_rows=None):
        self.created = []
        self._merchant_rows = merchant_rows or {}

    async def create(self, model, data, **options):
        payload = {"data": data, **options}
        self.created.append((model, payload["data"]))
        return {"data": {"id": len(self.created)}}

    async def update(self, model, where=None, data=None, **options):
        payload = {"where": where or {}, "data": data, **options}
        return {"data": {}}

    async def fetch(self, model, where=None, **options):
        params = {**(where or {}), **options}
        if model != "merchant_accounts":
            return {"data": []}
        if "stripe_account_id" in params:
            row = self._merchant_rows.get(("stripe_account_id", params["stripe_account_id"]))
        elif "user_id" in params:
            row = self._merchant_rows.get(("user_id", params["user_id"]))
        else:
            row = None
        return {"data": [row] if row else []}


class _FakePayments:
    def __init__(self, merchant_rows=None):
        self._kirak = _FakeKirakEngine(merchant_rows)

    @property
    def logger(self):
        import logging
        return logging.getLogger("test")


def _connect_provider(merchant_rows=None):
    from kirak.payments.services.stripe_connect import StripeConnectProvider
    return StripeConnectProvider(
        # Absolute redirects: Stripe refuses a relative one, so Kirak's default cannot create a
        # session (test_stripe_redirect_urls.py).
        config={"secret_key": "sk_test_fake",
                "success_url": "https://shop.example/payment/success",
                "cancel_url": "https://shop.example/payment/cancel"},
        payments=_FakePayments(merchant_rows),
    )


class TestResolveMerchant:
    async def test_resolves_by_merchant_user_id(self):
        merchant_row = {"stripe_account_id": "acct_merchant", "charges_enabled": True}
        provider = _connect_provider({("user_id", 99): merchant_row})
        result = await provider._resolve_merchant(99, None)
        assert result == merchant_row

    async def test_returns_none_when_neither_identifier_given(self):
        provider = _connect_provider({})
        result = await provider._resolve_merchant(None, None)
        assert result is None

    async def test_prefers_stripe_account_id_when_both_given(self):
        by_account = {"stripe_account_id": "acct_x", "charges_enabled": True}
        provider = _connect_provider({("stripe_account_id", "acct_x"): by_account})
        result = await provider._resolve_merchant(999, "acct_x")
        assert result == by_account


CONNECT_SESSION = {"id": "cs_test_1", "url": "https://checkout.stripe.com/cs_test_1"}


class TestCreateConnectCheckout:
    async def test_checkout_uses_merchant_user_id_not_customer_user_id(self):
        merchant_row = {
            "stripe_account_id": "acct_merchant", "charges_enabled": True,
            "platform_fee_percent": 10.0,
        }
        # Merchant account keyed on the MERCHANT's user_id (99), not the customer's (42).
        provider = _connect_provider({("user_id", 99): merchant_row})

        fake_stripe(provider, {("POST", "checkout/sessions"): CONNECT_SESSION})
        result = await provider._create_connect_checkout({
            "user_id": 42,             # customer
            "merchant_user_id": 99,    # merchant -- the bug ignored this field
            "amount": 1999,
            "name": "Service",
        })

        assert result["status"] == "success"
        assert result["data"]["session_id"] == "cs_test_1"
        assert result["data"]["reference"].startswith("kirak-")

    async def test_does_not_fall_back_to_customer_own_account(self):
        """Regression guard: a merchant account that happens to exist under the
        CUSTOMER's own user_id must not be used when merchant_user_id points
        elsewhere and has no account."""
        wrong_merchant = {"stripe_account_id": "acct_customer_own", "charges_enabled": True}
        provider = _connect_provider({("user_id", 42): wrong_merchant})  # keyed by customer's id

        with pytest.raises(KirakException) as ei:
            await provider._create_connect_checkout({
                "user_id": 42,
                "merchant_user_id": 99,   # no merchant account exists for 99
                "amount": 1999,
                "name": "Service",
            })
        assert ei.value.status_code == 404

    async def test_missing_merchant_identifier_is_400(self):
        provider = _connect_provider({})
        with pytest.raises(KirakException) as ei:
            await provider._create_connect_checkout({
                "user_id": 42, "amount": 1999, "name": "Service",
            })
        assert ei.value.status_code == 400

    async def test_idempotency_key_is_forwarded_to_stripe(self):
        merchant_row = {
            "stripe_account_id": "acct_merchant", "charges_enabled": True,
            "platform_fee_percent": 10.0,
        }
        provider = _connect_provider({("user_id", 99): merchant_row})
        calls = fake_stripe(provider, {("POST", "checkout/sessions"): CONNECT_SESSION})
        await provider._create_connect_checkout({
            "user_id": 42, "merchant_user_id": 99, "amount": 1999, "name": "Service",
            "idempotency_key": "key-1",
        })
        sent = calls[0].idempotency_key
        assert sent.startswith("kirak-") and sent != "key-1"


class TestConnectSubscriptionsFlag:
    """Connect checkout is payment-mode only, so it declares
    SUPPORTS_SUBSCRIPTIONS = False and initiate_payment refuses type="subscription"."""

    async def test_subscription_initiate_is_501(self):
        from kirak.payments.operations.initiate_payment import _initiate_payment

        provider = _connect_provider()

        class _Payments:
            require_auth = False
            _logger = provider.logger

            def _get_provider(self, name=None):
                return provider

        params = {
            "user_id": "1", "amount": 1999, "currency": "USD", "name": "Pro",
            "type": "subscription", "provider": "connect",
        }
        with pytest.raises(KirakException) as ei:
            await _initiate_payment(_Payments(), "payments", params, {"role": "admin", "user_id": "1"})
        assert ei.value.code == "NOT_SUPPORTED"
        assert ei.value.status_code == 501

    async def test_connect_checkout_with_subscription_type_is_501(self):
        """Regression: _connect_checkout used to call initiate_payment directly with no
        SUPPORTS_SUBSCRIPTIONS check, so a subscription-type Connect checkout silently
        created a one-time payment-mode session while storing transaction_type
        "subscription"."""
        from kirak.payments.operations.connect import _connect_checkout

        merchant_row = {
            "stripe_account_id": "acct_merchant", "charges_enabled": True,
            "platform_fee_percent": 10.0,
        }
        provider = _connect_provider({("user_id", 99): merchant_row})

        class _Payments:
            require_auth = False
            _logger = provider.logger

            def _get_connect_provider(self, params):
                return provider

        params = {
            "user_id": 42, "merchant_user_id": 99, "amount": 1999, "currency": "USD",
            "name": "Pro", "type": "subscription",
        }
        calls = fake_stripe(provider, {})
        with pytest.raises(KirakException) as ei:
            await _connect_checkout(_Payments(), "payments", params, {"role": "admin", "user_id": "1"})
        assert ei.value.code == "NOT_SUPPORTED"
        assert ei.value.status_code == 501
        assert calls == []
        assert provider.payments._kirak.created == []


def _webhook_provider(merchant_rows=None, connect_webhook_secret=CONNECT_WEBHOOK_SECRET):
    from kirak.payments.services.stripe_connect import StripeConnectProvider
    return StripeConnectProvider(
        config={"secret_key": "sk_test_fake", "webhook_secret": connect_webhook_secret},
        payments=_FakePayments(merchant_rows),
    )


class TestVerifyPayment:
    async def test_stripe_error_raises(self):
        provider = _connect_provider()
        fake_stripe(provider, {("GET", "payment_intents/pi_123"): stripe_refusal(400)})
        with pytest.raises(KirakException) as ei:
            await provider.verify_payment({"payment_id": "pi_123"})
        assert ei.value.status_code == 400

    async def test_success_returns_envelope(self):
        provider = _connect_provider()
        fake_stripe(provider, {("GET", "payment_intents/pi_123"): {"id": "pi_123", "status": "succeeded"}})
        result = await provider.verify_payment({"payment_id": "pi_123"})
        assert result["status"] == "success"
        assert result["data"]["status"] == "succeeded"

    async def test_the_merchant_account_is_sent(self):
        """A connected account's PaymentIntent is only visible with Stripe-Account set."""
        provider = _connect_provider()
        calls = fake_stripe(provider, {("GET", "payment_intents/pi_123"): {"id": "pi_123", "status": "succeeded"}})
        await provider.verify_payment({"payment_id": "pi_123", "stripe_account_id": "acct_merchant"})
        assert calls[0].account == "acct_merchant"


class TestRefundPayment:
    async def test_stripe_error_raises(self):
        provider = _connect_provider()
        fake_stripe(provider, {("POST", "refunds"): stripe_refusal(400)})
        with pytest.raises(KirakException) as ei:
            await provider.refund_payment({"payment_id": "pi_123"})
        assert ei.value.status_code == 400

    async def test_success_returns_envelope(self):
        provider = _connect_provider()
        fake_stripe(provider, {("POST", "refunds"): {"id": "re_123", "status": "succeeded"}})
        result = await provider.refund_payment({"payment_id": "pi_123"})
        assert result["status"] == "success"
        assert result["data"] == {"refund_id": "re_123", "status": "succeeded"}

    async def test_the_fee_and_transfer_are_reversed(self):
        provider = _connect_provider()
        calls = fake_stripe(provider, {("POST", "refunds"): {"id": "re_123", "status": "succeeded"}})
        await provider.refund_payment({"payment_id": "pi_123"})
        assert calls[0].params == {"payment_intent": "pi_123", "reverse_transfer": True,
                                   "refund_application_fee": True}

    async def test_idempotency_key_is_forwarded_to_stripe(self):
        provider = _connect_provider()
        calls = fake_stripe(provider, {("POST", "refunds"): {"id": "re_123", "status": "succeeded"}})
        await provider.refund_payment({"payment_id": "pi_123", "idempotency_key": "key-1"})
        expected = provider._gateway_idempotency_key("refund", "pi_123", {"idempotency_key": "key-1"})
        assert calls[0].idempotency_key == expected != "key-1"


class TestConnectHandleWebhook:
    async def test_missing_webhook_secret_raises(self):
        provider = _webhook_provider(connect_webhook_secret="")
        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook({"payload": b'{"type":"x"}', "signature": "sig"})
        assert ei.value.status_code == 500

    async def test_invalid_signature_raises(self):
        provider = _webhook_provider()
        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook({"payload": b'{"type":"x"}', "signature": "t=1,v1=" + "0" * 64})
        assert ei.value.status_code == 400

    async def test_the_platform_secret_is_tried_when_the_connect_one_fails(self):
        """Two endpoints deliver here with two different secrets, so a signature the first
        secret rejects is control flow, not a refusal."""
        provider = _webhook_provider()
        provider.platform_webhook_secret = "whsec_platform_test"
        payload, signature = connect_event({"type": "some.unhandled.event", "data": {"object": {}}},
                                           secret="whsec_platform_test")
        result = await provider.handle_webhook({"payload": payload, "signature": signature})
        assert result["status"] == "success"

    async def test_success_returns_envelope_with_event_type(self):
        provider = _webhook_provider()
        payload, signature = connect_event({"type": "some.unhandled.event", "data": {"object": {}}})
        result = await provider.handle_webhook({"payload": payload, "signature": signature})
        assert result["status"] == "success"
        assert result["data"]["event_type"] == "some.unhandled.event"

    async def test_dispatch_failure_raises_instead_of_success(self):
        """A reachable event-handler failure (malformed account payload, no
        "id" key) must raise KirakException, not be wrapped as success."""
        provider = _webhook_provider()
        payload, signature = connect_event({"type": "account.updated", "data": {"object": {}}})
        with pytest.raises(KirakException) as ei:
            await provider.handle_webhook({"payload": payload, "signature": signature})
        assert ei.value.code == "WEBHOOK_EVENT_PROCESSING_FAILED"


class TestCreateOnboardingLink:
    async def test_no_connected_account_raises(self):
        provider = _connect_provider({})
        with pytest.raises(KirakException) as ei:
            await provider.create_onboarding_link({"user_id": 1})
        assert ei.value.status_code == 404

    async def test_stripe_error_raises(self):
        provider = _connect_provider()
        fake_stripe(provider, {("POST", "account_links"): stripe_refusal(400)})
        with pytest.raises(KirakException) as ei:
            await provider.create_onboarding_link({"stripe_account_id": "acct_1"})
        assert ei.value.status_code == 400
        # Its own code, so a caller tells a failed onboarding link from any other refusal.
        assert ei.value.code == "CONNECT_LINK_ERROR"

    async def test_success_returns_envelope(self):
        provider = _connect_provider()
        fake_stripe(provider, {
            ("POST", "account_links"): {"url": "https://connect.stripe.com/setup/x", "expires_at": 12345},
        })
        result = await provider.create_onboarding_link({"stripe_account_id": "acct_1"})
        assert result["status"] == "success"
        assert result["data"]["url"] == "https://connect.stripe.com/setup/x"
        assert result["data"]["expires_at"] == 12345


class TestGetAccountStatus:
    async def test_no_connected_account_raises(self):
        provider = _connect_provider({})
        with pytest.raises(KirakException) as ei:
            await provider.get_account_status({"user_id": 1})
        assert ei.value.status_code == 404

    async def test_stripe_error_raises(self):
        provider = _connect_provider()
        fake_stripe(provider, {("GET", "accounts/acct_1"): stripe_refusal(400)})
        with pytest.raises(KirakException) as ei:
            await provider.get_account_status({"stripe_account_id": "acct_1"})
        assert ei.value.status_code == 400

    async def test_success_returns_envelope(self):
        provider = _connect_provider()
        fake_stripe(provider, {("GET", "accounts/acct_1"): {
            "id": "acct_1", "charges_enabled": True, "payouts_enabled": True, "details_submitted": True,
        }})
        result = await provider.get_account_status({"stripe_account_id": "acct_1"})
        assert result["status"] == "success"
        assert result["data"]["account_status"] == "active"
        assert result["data"]["onboarding_complete"] is True


MERCHANT_1 = {("user_id", "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"): {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "stripe_account_id": "acct_1", "charges_enabled": True}}


class TestUpdateMerchantFee:
    async def test_db_error_raises(self):
        provider = _connect_provider(MERCHANT_1)
        provider._kirak_update = AsyncMock(side_effect=RuntimeError("db down"))
        with pytest.raises(KirakException) as ei:
            await provider.update_merchant_fee({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "platform_fee_percent": 5})
        assert ei.value.status_code == 500

    async def test_success_returns_envelope(self):
        provider = _connect_provider(MERCHANT_1)
        result = await provider.update_merchant_fee({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "platform_fee_percent": 7.5})
        assert result["status"] == "success"
        assert result["data"]["user_id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"
        assert result["data"]["platform_fee_percent"] == 7.5

    async def test_stores_the_given_fee(self):
        provider = _connect_provider(MERCHANT_1)
        provider._kirak_update = AsyncMock(return_value={"data": {}})
        await provider.update_merchant_fee({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "platform_fee_percent": 0})
        assert provider._kirak_update.call_args.kwargs["data"] == {"platform_fee_percent": 0.0}

    @pytest.mark.parametrize("fee", [None, -1, 100.5, "5", True])
    async def test_a_missing_or_invalid_fee_is_400(self, fee):
        provider = _connect_provider()
        params = {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"} if fee is None else {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "platform_fee_percent": fee}
        with pytest.raises(KirakException) as ei:
            await provider.update_merchant_fee(params)
        assert (ei.value.status_code, ei.value.code) == (400, "INVALID_PLATFORM_FEE")

    async def test_an_unknown_merchant_is_404(self):
        """An admin tool must not be told the fee was set when nothing was stored."""
        provider = _connect_provider()
        provider._kirak_update = AsyncMock()
        with pytest.raises(KirakException) as ei:
            await provider.update_merchant_fee({"user_id": 999999, "platform_fee_percent": 5})
        assert (ei.value.status_code, ei.value.code) == (404, "MERCHANT_ACCOUNT_NOT_FOUND")
        provider._kirak_update.assert_not_called()


NEW_ACCOUNT = {"id": "acct_new", "charges_enabled": False, "payouts_enabled": False,
               "details_submitted": False}
NEW_LINK = {"url": "https://connect.stripe.com/setup/new", "expires_at": 999}


def _account_and_link(provider):
    return fake_stripe(provider, {("POST", "accounts"): NEW_ACCOUNT,
                                  ("POST", "account_links"): NEW_LINK})


def _stored_fee(provider):
    [(model, row)] = provider.payments._kirak.created
    assert model == "merchant_accounts"
    return row["platform_fee_percent"]


class TestPlatformFeeSetting:
    """The fee is configurable: no hard-coded 5% / 10%."""

    def test_default_is_ten_percent(self):
        assert _connect_provider().platform_fee_percent == 10.0

    def test_kirak_json_sets_it(self):
        from kirak.payments.services.stripe_connect import StripeConnectProvider
        provider = StripeConnectProvider(config={"secret_key": "sk_test_fake", "platform_fee_percent": 2.5})
        assert provider.platform_fee_percent == 2.5

    @pytest.mark.parametrize("fee", [-0.1, 101, "10", True, None])
    def test_an_invalid_setting_stops_startup(self, fee):
        from kirak.core.exceptions import ConfigurationError
        from kirak.payments.services.stripe_connect import StripeConnectProvider
        with pytest.raises(ConfigurationError, match="platform_fee_percent"):
            StripeConnectProvider(config={"secret_key": "sk_test_fake", "platform_fee_percent": fee})

    async def test_onboarding_stores_the_instance_default(self):
        from kirak.payments.services.stripe_connect import StripeConnectProvider
        provider = StripeConnectProvider(
            config={"secret_key": "sk_test_fake", "platform_fee_percent": 3}, payments=_FakePayments({}),
        )
        _account_and_link(provider)
        await provider.create_merchant_account({"user_id": 1})
        assert _stored_fee(provider) == 3.0

    async def test_onboarding_stores_a_given_fee(self):
        provider = _connect_provider({})
        _account_and_link(provider)
        await provider.create_merchant_account({"user_id": 1, "platform_fee_percent": 7.5})
        assert _stored_fee(provider) == 7.5

    async def test_onboarding_refuses_an_invalid_fee_before_creating_the_account(self):
        provider = _connect_provider({})
        calls = fake_stripe(provider, {})
        with pytest.raises(KirakException) as ei:
            await provider.create_merchant_account({"user_id": 1, "platform_fee_percent": 150})
        assert ei.value.code == "INVALID_PLATFORM_FEE"
        assert calls == []

    @pytest.mark.parametrize("stored, expected", [(7.5, 75), (0, 0), (None, 30)])
    def test_application_fee_uses_the_stored_fee_or_the_default(self, stored, expected):
        from kirak.payments.services.stripe_connect import StripeConnectProvider
        provider = StripeConnectProvider(config={"secret_key": "sk_test_fake", "platform_fee_percent": 3})
        assert provider._application_fee({"platform_fee_percent": stored}, 1000) == expected

    async def test_checkout_sends_the_merchants_fee_to_stripe(self):
        merchant_row = {"stripe_account_id": "acct_m", "charges_enabled": True, "platform_fee_percent": 12.5}
        provider = _connect_provider({("user_id", 99): merchant_row})
        calls = fake_stripe(provider, {("POST", "checkout/sessions"): CONNECT_SESSION})
        result = await provider._create_connect_checkout({
            "user_id": 42, "merchant_user_id": 99, "amount": 2000, "currency": "USD", "name": "Service",
        })
        sent = calls[0].params["payment_intent_data"]["application_fee_amount"]
        assert (sent, result["data"]["application_fee_amount"], result["data"]["fee_percent"]) == (250, 250, 12.5)


class TestCreateMerchantAccount:
    async def test_stripe_error_raises(self):
        provider = _connect_provider({})
        fake_stripe(provider, {("POST", "accounts"): stripe_refusal(400)})
        with pytest.raises(KirakException) as ei:
            await provider.create_merchant_account({"user_id": 1})
        assert ei.value.status_code == 400

    async def test_success_creates_new_account(self):
        provider = _connect_provider({})
        _account_and_link(provider)
        result = await provider.create_merchant_account({"user_id": 1, "email": "m@example.com"})
        assert result["status"] == "success"
        assert result["data"]["stripe_account_id"] == "acct_new"
        assert result["data"]["onboarding_url"] == "https://connect.stripe.com/setup/new"
        assert result["data"]["link_expires_at"] == 999

    async def test_existing_account_returns_new_onboarding_link(self):
        existing = {
            "stripe_account_id": "acct_existing", "onboarding_complete": False, "charges_enabled": False,
        }
        provider = _connect_provider({("user_id", 1): existing})
        fake_stripe(provider, {("POST", "account_links"): {
            "url": "https://connect.stripe.com/setup/existing", "expires_at": 111,
        }})
        result = await provider.create_merchant_account({"user_id": 1})
        assert result["status"] == "success"
        assert result["message"] == "Account already exists -- new onboarding link generated"
        assert result["data"]["stripe_account_id"] == "acct_existing"
        assert result["data"]["onboarding_url"] == "https://connect.stripe.com/setup/existing"


class TestCreateMerchantAccountIdempotency:
    async def test_existing_account_onboarding_link_failure_propagates(self):
        existing = {
            "stripe_account_id": "acct_123", "onboarding_complete": False, "charges_enabled": False,
        }
        provider = _connect_provider({("user_id", 1): existing})
        provider.create_onboarding_link = AsyncMock(
            side_effect=KirakException("stripe down", code="CONNECT_LINK_ERROR", status_code=500)
        )
        with pytest.raises(KirakException) as ei:
            await provider.create_merchant_account({"user_id": 1})
        assert ei.value.code == "CONNECT_LINK_ERROR"


class TestConnectCheckoutStoresPaymentIntent:
    async def test_transaction_id_becomes_the_payment_intent(self):
        class _Engine:
            def __init__(self):
                self.row = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "payment_status": "pending", "transaction_id": "cs_test_1"}

            async def update(self, model, where=None, data=None, **options):
                payload = {"where": where or {}, "data": data, **options}
                self.row.update(payload["data"])
                return {"data": {"updated_count": 1}}

            async def fetch(self, model, where=None, **options):
                params = {**(where or {}), **options}
                return {"data": [self.row]}

        from kirak.payments.services.stripe_connect import StripeConnectProvider
        provider = StripeConnectProvider(config={"secret_key": "sk_test_fake_key"})
        engine = _Engine()
        provider.payments = type("P", (), {"_kirak": engine, "logger": __import__("logging").getLogger("test")})()

        await provider._update_transaction_complete("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", {
            "payment_status": "completed",
            "stripe_transaction_id": "pi_real_456",
            "ipn_dump": {},
        }, once=True)

        assert engine.row["transaction_id"] == "pi_real_456"


@with_refunds_table
class _RefundEngine:
    """Same shape as test_stripe_refunds.py's FakeEngine, for Connect's own provider."""

    def __init__(self):
        self.rows = {"0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001": {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "payment_status": "completed", "transaction_id": "pi_real_123"}}

    async def update(self, model, where=None, data=None, **options):
        payload = {"where": where or {}, "data": data, **options}
        self.rows[payload["where"]["id"]].update(payload["data"])
        return {"data": {"updated_count": 1}}

    async def fetch(self, model, where=None, **options):
        params = {**(where or {}), **options}
        if "id" in params:
            return {"data": [r for r in self.rows.values() if r["id"] == params["id"]]}
        tid = params.get("transaction_id")
        return {"data": [r for r in self.rows.values() if r.get("transaction_id") == tid]}


def _refund_provider(engine):
    from kirak.payments.services.stripe_connect import StripeConnectProvider
    provider = StripeConnectProvider(config={"secret_key": "sk_test_fake_key"})
    provider.payments = type("P", (), {"_kirak": engine, "logger": __import__("logging").getLogger("test")})()
    return provider


def _charge_refunded_event(refund_id="re_1", pi_id="pi_real_123", amount=1000, amount_refunded=1000):
    return {
        "payment_intent": pi_id,
        "id": "ch_1",
        "amount_refunded": amount_refunded,
        "refunds": {"data": [{"id": refund_id, "amount": amount}]},
    }


class TestConnectRefund:
    """Regression: Stripe Connect had no charge.refunded handling at all --
    a refund on a Connect checkout never updated the transaction or reported an event."""

    async def test_charge_refunded_is_in_the_event_map(self):
        from kirak.payments.services.stripe_connect import StripeConnectProvider
        assert StripeConnectProvider.EVENT_MAP["charge.refunded"] == "refund_completed"

    async def test_first_delivery_marks_refunded_and_records_the_refund(self):
        engine = _RefundEngine()
        result = await _refund_provider(engine)._on_charge_refunded(_charge_refunded_event())
        assert result["success"] is True
        assert "already_processed" not in result
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "refunded"
        [entry] = engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["refunded_meta"]["refunds"]
        assert (entry["id"], entry["amount"]) == ("re_1", 1000)

    async def test_a_partial_refund_is_partially_refunded(self):
        engine = _RefundEngine()
        event = dict(_charge_refunded_event(amount=300, amount_refunded=300), amount=1000)
        result = await _refund_provider(engine)._on_charge_refunded(event)
        assert result["payment_status"] == "partially_refunded"
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "partially_refunded"

    async def test_deauthorization_disables_the_events_account(self):
        """data.object is the Application (ca_...); the account is on the event itself."""
        updates = []

        class _Engine:
            async def update(self, model, where=None, data=None, **options):
                payload = {"where": where or {}, "data": data, **options}
                updates.append((model, payload["where"], payload["data"]))
                return {"data": {"updated_count": 1}}

        provider = _refund_provider(_Engine())
        event = {"type": "account.application.deauthorized", "account": "acct_1", "data": {"object": {"id": "ca_1", "object": "application"}}}
        result = await provider._dispatch_connect_event(event)
        assert result["stripe_account_id"] == "acct_1"
        assert updates == [("merchant_accounts", {"stripe_account_id": "acct_1"}, {
            "account_status": "DEAUTHORIZED", "charges_enabled": False, "onboarding_complete": False,
        })]

    async def test_repeat_delivery_is_skipped(self):
        engine = _RefundEngine()
        provider = _refund_provider(engine)
        await provider._on_charge_refunded(_charge_refunded_event())
        engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] = "REFUNDED_THEN_CHANGED"  # sentinel: must not be touched again
        result = await provider._on_charge_refunded(_charge_refunded_event())
        assert result["already_processed"] is True
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "REFUNDED_THEN_CHANGED"

    async def test_a_charge_without_a_payment_intent_is_not_ours(self):
        """Acknowledged and left alone, not a 500 the gateway retries for days."""
        engine = _RefundEngine()
        result = await _refund_provider(engine)._on_charge_refunded({"id": "ch_1"})
        assert result["already_processed"] is True

    async def test_dispatched_through_dispatch_connect_event(self):
        engine = _RefundEngine()
        provider = _refund_provider(engine)
        event = {"type": "charge.refunded", "data": {"object": _charge_refunded_event()}}
        result = await provider._dispatch_connect_event(event)
        assert result["success"] is True
        assert engine.rows["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]["payment_status"] == "refunded"

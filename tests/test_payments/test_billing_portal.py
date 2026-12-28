"""get_billing_portal must degrade gracefully for providers without one,
instead of raising AttributeError."""
import pytest

from kirak.core.exceptions import KirakException


class TestBillingPortalDefault:
    async def test_razorpay_returns_not_supported(self):
        pytest.importorskip("razorpay", reason="razorpay not installed")
        from kirak.payments.services.razorpay import RazorpayProvider
        provider = RazorpayProvider(config={"key_id": "rzp_test_fake", "key_secret": "fake"})
        with pytest.raises(KirakException) as ei:
            await provider.get_billing_portal({"user_id": "1"})
        assert ei.value.code == "NOT_SUPPORTED"
        assert ei.value.status_code == 501

    async def test_square_returns_not_supported(self):
        pytest.importorskip("square", reason="square not installed")
        from kirak.payments.services.square import SquareProvider
        provider = SquareProvider(config={
            "access_token": "fake", "location_id": "loc1", "environment": "sandbox",
        })
        with pytest.raises(KirakException) as ei:
            await provider.get_billing_portal({"user_id": "1"})
        assert ei.value.code == "NOT_SUPPORTED"

    async def test_stripe_connect_returns_not_supported(self):
        from kirak.payments.services.stripe_connect import StripeConnectProvider
        provider = StripeConnectProvider(config={"secret_key": "sk_test_fake"})
        with pytest.raises(KirakException) as ei:
            await provider.get_billing_portal({"user_id": "1"})
        assert ei.value.code == "NOT_SUPPORTED"

    async def test_stripe_still_overrides_with_a_real_implementation(self):
        from kirak.payments.services.stripe import StripeProvider
        provider = StripeProvider(config={"secret_key": "sk_test_fake"})
        # Stripe's own implementation validates user_id itself -- a different
        # error code proves it did NOT fall through to the base default.
        with pytest.raises(KirakException) as ei:
            await provider.get_billing_portal({})
        assert ei.value.code != "NOT_SUPPORTED"

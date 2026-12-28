# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Tests for capability mixin ABCs and PaymentProvider.capabilities introspection."""

import pytest

from kirak.core.exceptions import KirakException
from kirak.payments.providers.base import PaymentProvider
from kirak.payments.providers.capabilities import (
    SupportsCancelSubscription,
    SupportsDisputeEvidence,
    SupportsDisputeRead,
    SupportsDisputes,
    SupportsOffSessionCharge,
    SupportsPause,
    SupportsPaymentMethods,
    SupportsSubscriptionLifecycle,
    SupportsUpdateSubscription,
)


class _NoCapabilityProvider(PaymentProvider):
    """Implements only the mandatory 4-method contract -- no capabilities."""

    async def initiate_payment(self, params):
        return {"success": True}

    async def verify_payment(self, params):
        return {"success": True}

    async def refund_payment(self, params):
        return {"success": True}

    async def handle_webhook(self, params):
        return {"success": True}


class _LifecycleAndPauseProvider(_NoCapabilityProvider, SupportsSubscriptionLifecycle, SupportsPause):
    async def cancel_subscription(self, params):
        return {"success": True}

    async def update_subscription(self, params):
        return {"success": True}

    async def pause_subscription(self, params):
        return {"success": True}

    async def resume_subscription(self, params):
        return {"success": True}


class _PaymentMethodsProvider(_NoCapabilityProvider, SupportsPaymentMethods):
    async def attach_payment_method(self, params):
        return {"success": True}

    async def list_payment_methods(self, params):
        return {"success": True}

    async def detach_payment_method(self, params):
        return {"success": True}

    async def set_default_payment_method(self, params):
        return {"success": True}


class _DisputesProvider(_NoCapabilityProvider, SupportsDisputes):
    async def get_dispute(self, params):
        return {"success": True}

    async def submit_dispute_evidence(self, params):
        return {"success": True}


class _CancelOnlySubscriptionProvider(_NoCapabilityProvider, SupportsCancelSubscription):
    """Some gateways (Paystack, Flutterwave, Omise) can cancel but not change plan."""

    async def cancel_subscription(self, params):
        return {"success": True}


class TestCapabilitiesIntrospection:
    def test_plain_provider_only_reports_the_subscriptions_flag(self):
        """SUPPORTS_SUBSCRIPTIONS defaults to True, so a provider with none of
        the optional mixins still reports the "subscriptions" capability."""
        provider = _NoCapabilityProvider(config={})
        assert provider.capabilities == frozenset({"subscriptions"})

    def test_lifecycle_and_pause_are_both_reported(self):
        provider = _LifecycleAndPauseProvider(config={})
        assert provider.capabilities == frozenset({
            "subscription_cancel", "subscription_update", "subscription_lifecycle", "pause", "subscriptions",
        })

    def test_payment_methods_is_reported(self):
        provider = _PaymentMethodsProvider(config={})
        assert provider.capabilities == frozenset({"payment_methods", "subscriptions"})

    def test_disputes_is_reported(self):
        provider = _DisputesProvider(config={})
        assert provider.capabilities == frozenset({"dispute_read", "dispute_evidence", "disputes", "subscriptions"})

    def test_cancel_only_provider_reports_the_granular_name_not_the_combined_one(self):
        provider = _CancelOnlySubscriptionProvider(config={})
        assert "subscription_cancel" in provider.capabilities
        assert "subscription_lifecycle" not in provider.capabilities
        assert "subscription_update" not in provider.capabilities


class TestCapabilityMixinsAreAbstract:
    def test_subscription_lifecycle_requires_both_methods(self):
        class _Incomplete(_NoCapabilityProvider, SupportsSubscriptionLifecycle):
            async def cancel_subscription(self, params):
                return {"success": True}
            # update_subscription is missing on purpose

        with pytest.raises(TypeError, match="abstract"):
            _Incomplete(config={})

    def test_pause_requires_both_methods(self):
        class _Incomplete(_NoCapabilityProvider, SupportsPause):
            async def pause_subscription(self, params):
                return {"success": True}
            # resume_subscription is missing on purpose

        with pytest.raises(TypeError, match="abstract"):
            _Incomplete(config={})


class _MethodsOnlyProvider(_NoCapabilityProvider, SupportsPaymentMethods):
    async def detach_payment_method(self, params):
        return {"success": True}

    async def set_default_payment_method(self, params):
        return {"success": True}


class _OffSessionProvider(_NoCapabilityProvider, SupportsOffSessionCharge):
    async def charge_off_session(self, params):
        return {"success": True}


class TestPaymentMethodsContract:
    def test_detach_and_default_are_enough(self):
        assert _MethodsOnlyProvider(config={}).capabilities == frozenset({"payment_methods", "subscriptions"})

    def test_detach_is_required(self):
        class _Incomplete(_NoCapabilityProvider, SupportsPaymentMethods):
            async def set_default_payment_method(self, params):
                return {"success": True}

        with pytest.raises(TypeError):
            _Incomplete(config={})

    async def test_setup_defaults_to_not_supported(self):
        with pytest.raises(KirakException) as ei:
            await _MethodsOnlyProvider(config={}).start_payment_method_setup({})
        assert ei.value.status_code == 501
        assert ei.value.code == "NOT_SUPPORTED"

    async def test_attach_defaults_to_not_supported(self):
        with pytest.raises(KirakException) as ei:
            await _MethodsOnlyProvider(config={}).attach_payment_method({})
        assert ei.value.status_code == 501

    def test_off_session_is_reported(self):
        assert _OffSessionProvider(config={}).capabilities == frozenset({"off_session", "subscriptions"})

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Tests for Payments.list_provider_capabilities and GET /payments/providers.

Lets a caller discover what a configured provider instance supports without trying it
and catching a 501.
"""
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from kirak.payments.payments import Payments
from kirak.payments.providers.base import PaymentProvider
from kirak.payments.providers.capabilities import (
    SupportsCancelSubscription, SupportsDisputeEvidence, SupportsDisputeRead, SupportsDisputes,
    SupportsSubscriptionLifecycle, SupportsUpdateSubscription,
)
from kirak.payments.router import get_router


class _PlainProvider(PaymentProvider):
    TYPE_NAME = "plain"

    async def initiate_payment(self, params): ...
    async def verify_payment(self, params): ...
    async def refund_payment(self, params): ...
    async def handle_webhook(self, params): ...


class _RichProvider(_PlainProvider, SupportsSubscriptionLifecycle, SupportsDisputes):
    TYPE_NAME = "rich"

    async def get_billing_portal(self, params):
        return {}

    async def cancel_subscription(self, params): ...
    async def update_subscription(self, params): ...
    async def get_dispute(self, params): ...
    async def submit_dispute_evidence(self, params): ...


class _HalfProvider(_PlainProvider, SupportsCancelSubscription, SupportsDisputeRead):
    TYPE_NAME = "half"

    async def cancel_subscription(self, params): ...
    async def get_dispute(self, params): ...


class _GranularProvider(_HalfProvider, SupportsUpdateSubscription, SupportsDisputeEvidence):
    TYPE_NAME = "granular"

    async def update_subscription(self, params): ...
    async def submit_dispute_evidence(self, params): ...


class _ConnectProvider(_PlainProvider):
    TYPE_NAME = "stripe_connect"
    # Matches StripeConnectProvider: checkout is payment-mode only.
    SUPPORTS_SUBSCRIPTIONS = False


def _module(providers: dict):
    module = Payments()
    module._providers = SimpleNamespace(names=list(providers))
    module._get_provider = lambda name=None: providers[name]
    return module


class TestListProviderCapabilities:
    def test_plain_provider_reports_only_the_subscriptions_flag(self):
        """SUPPORTS_SUBSCRIPTIONS defaults to True."""
        module = _module({"stripe": _PlainProvider(config={})})
        result = module.list_provider_capabilities()
        assert result["data"]["providers"] == [
            {"name": "stripe", "type": "plain", "capabilities": ["subscriptions"]},
        ]

    def test_mixin_capabilities_are_reported(self):
        """_RichProvider subclasses the combined mixins directly, the same way Stripe,
        Razorpay and Square do -- so it reports both the granular and combined names."""
        module = _module({"rich": _RichProvider(config={})})
        [entry] = module.list_provider_capabilities()["data"]["providers"]
        assert "disputes" in entry["capabilities"]
        assert "subscription_lifecycle" in entry["capabilities"]
        assert "dispute_read" in entry["capabilities"]
        assert "dispute_evidence" in entry["capabilities"]
        assert "subscription_cancel" in entry["capabilities"]
        assert "subscription_update" in entry["capabilities"]
        assert "subscriptions" in entry["capabilities"]

    def test_both_granular_mixins_report_the_combined_names(self):
        """A provider subclassing both halves (not the combined mixin) implements the
        whole lifecycle / disputes interface, so it reports the combined names too."""
        module = _module({"granular": _GranularProvider(config={})})
        [entry] = module.list_provider_capabilities()["data"]["providers"]
        assert "subscription_lifecycle" in entry["capabilities"]
        assert "disputes" in entry["capabilities"]

    def test_one_granular_half_reports_no_combined_name(self):
        module = _module({"half": _HalfProvider(config={})})
        [entry] = module.list_provider_capabilities()["data"]["providers"]
        assert "subscription_cancel" in entry["capabilities"]
        assert "dispute_read" in entry["capabilities"]
        assert "subscription_lifecycle" not in entry["capabilities"]
        assert "disputes" not in entry["capabilities"]

    def test_billing_portal_is_reported_when_overridden(self):
        module = _module({"rich": _RichProvider(config={})})
        [entry] = module.list_provider_capabilities()["data"]["providers"]
        assert "billing_portal" in entry["capabilities"]

    def test_billing_portal_is_not_reported_by_default(self):
        module = _module({"stripe": _PlainProvider(config={})})
        [entry] = module.list_provider_capabilities()["data"]["providers"]
        assert "billing_portal" not in entry["capabilities"]

    def test_connect_is_reported_for_the_connect_provider_type(self):
        module = _module({"stripe_connect": _ConnectProvider(config={})})
        [entry] = module.list_provider_capabilities()["data"]["providers"]
        assert entry["capabilities"] == ["connect"]

    def test_subscriptions_is_present_for_a_default_provider_and_absent_for_connect(self):
        module = _module({
            "stripe": _PlainProvider(config={}),
            "stripe_connect": _ConnectProvider(config={}),
        })
        entries = {p["name"]: p["capabilities"] for p in module.list_provider_capabilities()["data"]["providers"]}
        assert "subscriptions" in entries["stripe"]
        assert "subscriptions" not in entries["stripe_connect"]

    def test_lists_every_configured_instance(self):
        module = _module({
            "stripe": _PlainProvider(config={}),
            "rich": _RichProvider(config={}),
        })
        names = {p["name"] for p in module.list_provider_capabilities()["data"]["providers"]}
        assert names == {"stripe", "rich"}


def _client(module):
    from kirak.core.exceptions import KirakException

    app = FastAPI()
    app.include_router(get_router(module), prefix="/payments")

    @app.exception_handler(KirakException)
    async def _handler(request, exc):
        return JSONResponse(status_code=exc.status_code, content={"code": exc.code})

    return TestClient(app)


class TestProvidersRoute:
    def test_get_providers_returns_the_listing(self, open_payments):
        module = open_payments()
        module._providers = SimpleNamespace(names=["stripe"])
        provider = _PlainProvider(config={})
        module._get_provider = lambda name=None: provider

        response = _client(module).get("/payments/providers")

        assert response.status_code == 200
        assert response.json()["data"]["providers"] == [
            {"name": "stripe", "type": "plain", "capabilities": ["subscriptions"]},
        ]

    def test_an_anonymous_caller_is_refused_when_auth_is_required(self):
        """Instance names and what each can do are not for anonymous visitors."""
        module = _module({"stripe": _PlainProvider(config={})})
        assert module.require_auth is True

        response = _client(module).get("/payments/providers")

        assert response.status_code == 401

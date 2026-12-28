# SPDX-License-Identifier: Apache-2.0
"""Named provider instances in the Payments module: selection, allow-list, event maps."""

from types import SimpleNamespace

import pytest

from kirak.core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.core.manifest import PaymentsManifest
from kirak.payments.payments import Payments
from kirak.payments.providers.base import PaymentProvider
from tests.test_payments.conftest import FakeCrud

# Its stand-in providers answer with placeholder data: these tests are about the dispatch, not the answer
pytestmark = pytest.mark.stub_answers


class _FakeProvider(PaymentProvider):
    TYPE_NAME = "fake"
    SECRET_FIELDS = ("api_token",)
    EVENT_MAP = {"fake.paid": "after_payment_completed"}
    WEBHOOK_SIGNATURE_HEADER = "x-fake-signature"

    async def initiate_payment(self, params):
        return create_success_response(data={"served_by": self.instance_name, "config": dict(self.config)})

    async def verify_payment(self, params):
        return create_success_response(data={"served_by": self.instance_name})

    async def refund_payment(self, params):
        return create_success_response(data={"served_by": self.instance_name})

    async def handle_webhook(self, params):
        return create_success_response(data={"event_type": params["payload"].decode()})


class _OtherProvider(_FakeProvider):
    TYPE_NAME = "other"
    EVENT_MAP = {"fake.paid": "after_payment_failed"}


PAYMENT = {"user_id": "u1", "amount": 1000, "currency": "USD", "name": "Pro", "type": "one_time"}


def _payments(providers, default="main", require_auth=False, **manifest_fields):
    """require_auth=False by default: this file is about provider selection, allow-listing
    and event maps, not authorization (covered separately in test_authorize.py and
    test_operation_auth.py) -- without it, every direct call below would be refused as an
    unauthenticated guest (Option B)."""
    manifest = PaymentsManifest(default_provider=default, providers=providers, require_auth=require_auth, **manifest_fields)
    instance = SimpleNamespace(manifest=SimpleNamespace(payments=manifest))
    module = Payments(kirak=FakeCrud(), kirak_instance=instance)
    module.register_provider("fake", _FakeProvider)
    module.register_provider("other", _OtherProvider)
    return module


TWO_FAKES = {
    "main": {"type": "fake", "label": "primary"},
    "backup": {"type": "fake", "label": "secondary"},
}


class TestSelection:
    async def test_default_provider_used_when_none_given(self):
        result = await _payments(TWO_FAKES).initiate_payment(dict(PAYMENT))
        assert result["data"]["served_by"] == "main"

    async def test_provider_param_selects_another_instance(self):
        result = await _payments(TWO_FAKES).initiate_payment({**PAYMENT, "provider": "backup"})
        assert result["data"]["served_by"] == "backup"
        assert result["data"]["config"]["label"] == "secondary"

    async def test_verify_and_refund_accept_provider(self):
        module = _payments(TWO_FAKES)
        with as_system():
            verified = await module.verify_payment({"payment_id": "p1", "provider": "backup"})
            refunded = await module.refund_payment({"payment_id": "p1", "provider": "backup"})
        assert verified["data"]["served_by"] == "backup"
        assert refunded["data"]["served_by"] == "backup"

    async def test_unlisted_provider_rejected(self):
        with pytest.raises(KirakException) as exc_info:
            await _payments(TWO_FAKES).initiate_payment({**PAYMENT, "provider": "stripe"})
        assert exc_info.value.code == "PROVIDER_NOT_CONFIGURED"
        assert exc_info.value.status_code == 400

    async def test_payment_service_param_is_no_longer_accepted(self):
        from kirak.core.exceptions import ValidationError

        with pytest.raises(ValidationError) as ei:
            await _payments(TWO_FAKES).initiate_payment({**PAYMENT, "payment_service": "backup"})
        assert ei.value.details["fields"][0] == {
            "field": "payment_service", "code": "unknown",
            "message": "'payment_service' is not a parameter of 'initiate_payment'"}

    def test_instance_name_is_recorded_for_the_transactions_table(self):
        provider = _payments(TWO_FAKES)._get_provider("backup")
        assert provider.instance_name == "backup"

    def test_instance_name_falls_back_to_type_when_built_directly(self):
        assert _FakeProvider({}, None).instance_name == "fake"


class TestConfig:
    def test_redirect_urls_default_from_module_settings(self):
        module = _payments({"main": {"type": "fake"}}, success_url="/ok", cancel_url="/no")
        config = module._get_provider("main").config
        assert (config["success_url"], config["cancel_url"]) == ("/ok", "/no")

    def test_redirect_urls_fall_back_to_constants(self):
        config = _payments({"main": {"type": "fake"}})._get_provider("main").config
        assert (config["success_url"], config["cancel_url"]) == ("/payment/success", "/payment/cancel")

    def test_instance_overrides_module_redirect_urls(self):
        module = _payments({"main": {"type": "fake", "success_url": "/mine"}}, success_url="/ok")
        assert module._get_provider("main").config["success_url"] == "/mine"

    def test_secrets_come_from_instance_scoped_env(self, monkeypatch):
        monkeypatch.setenv("KIRAK_PAYMENT_MAIN_API_TOKEN", "tok-main")
        monkeypatch.setenv("KIRAK_PAYMENT_BACKUP_API_TOKEN", "tok-backup")
        module = _payments(TWO_FAKES)
        assert module._get_provider("main").config["api_token"] == "tok-main"
        assert module._get_provider("backup").config["api_token"] == "tok-backup"

    def test_builtin_secrets_read_from_env_and_missing_secret_fails(self, monkeypatch):
        module = _payments({"stripe": {"type": "stripe"}}, default="stripe")
        monkeypatch.delenv("KIRAK_PAYMENT_STRIPE_SECRET_KEY", raising=False)
        with pytest.raises(ConfigurationError, match="secret_key"):
            module._get_provider("stripe")
        monkeypatch.setenv("KIRAK_PAYMENT_STRIPE_SECRET_KEY", "sk_test_x")
        monkeypatch.setenv("KIRAK_PAYMENT_STRIPE_WEBHOOK_SECRET", "whsec_x")
        provider = module._get_provider("stripe")
        assert provider.config["secret_key"] == "sk_test_x"
        assert provider.webhook_secret == "whsec_x"

    def test_builtin_type_can_be_named_anything(self, monkeypatch):
        monkeypatch.setenv("KIRAK_PAYMENT_STRIPE_EU_SECRET_KEY", "sk_test_eu")
        module = _payments({"stripe_eu": {"type": "stripe"}}, default="stripe_eu")
        provider = module._get_provider("stripe_eu")
        assert provider.instance_name == "stripe_eu"

    def test_square_defaults_to_sandbox(self, monkeypatch):
        pytest.importorskip("square")
        from kirak.payments.services import square as square_module
        seen = {}
        monkeypatch.setattr(square_module, "Square", lambda environment, token, **_: seen.update(env=environment))
        monkeypatch.setenv("KIRAK_PAYMENT_SQUARE_ACCESS_TOKEN", "tok")
        module = _payments({"square": {"type": "square", "location_id": "L1"}}, default="square")
        module._get_provider("square")
        assert seen["env"] == square_module.SquareEnvironment.SANDBOX


class TestRegistration:
    def test_custom_type_via_decorator(self):
        module = _payments({"main": {"type": "decorated"}})

        @module.register_provider("decorated")
        class Decorated(_FakeProvider):
            pass

        assert isinstance(module._get_provider("main"), Decorated)

    def test_cannot_shadow_a_builtin(self):
        with pytest.raises(ValueError, match="already registered"):
            _payments({}).register_provider("stripe", _FakeProvider)

    def test_must_subclass_payment_provider(self):
        with pytest.raises(TypeError, match="must subclass PaymentProvider"):
            _payments({}).register_provider("bad", object)

    def test_startup_validation_sees_custom_types_registered_early(self):
        module = _payments({"main": {"type": "acme"}})
        with pytest.raises(ConfigurationError, match="unknown type 'acme'"):
            module.provider_sets()[0].validate()
        module.register_provider("acme", _FakeProvider)
        module.provider_sets()[0].validate()

    def test_startup_validation_requires_a_configured_provider(self):
        module = _payments({}, default=None)
        with pytest.raises(ConfigurationError, match="No payments providers configured"):
            module.provider_sets()[0].validate()


class TestWebhookEventMaps:
    def _with_hooks(self, module):
        events = []

        async def any_webhook(payload):
            events.append(payload["data"]["event"])
            return payload

        module.hooks["payments"] = {"after_webhook": [any_webhook]}
        return events

    def _webhook(self, service, event):
        return {"service": service, "payload": event.encode(), "signature": "sig"}

    async def test_each_provider_uses_its_own_event_map(self):
        module = _payments({"main": {"type": "fake"}, "alt": {"type": "other"}})
        events = self._with_hooks(module)
        await module.handle_webhook(self._webhook("main", "fake.paid"))
        assert events == ["payment_completed"]
        events.clear()
        await module.handle_webhook(self._webhook("alt", "fake.paid"))
        assert events == ["payment_failed"]

    async def test_event_from_another_providers_map_is_not_named(self):
        class OnlyStripeEvents(_FakeProvider):
            EVENT_MAP = {"checkout.session.completed": "after_payment_completed"}

        module = _payments({"main": {"type": "narrow"}})
        module.register_provider("narrow", OnlyStripeEvents)
        events = self._with_hooks(module)
        await module.handle_webhook(self._webhook("main", "payment.updated"))
        assert events == [None]

    async def test_unlisted_webhook_service_rejected(self):
        module = _payments(TWO_FAKES)
        with pytest.raises(KirakException) as exc_info:
            await module.handle_webhook(self._webhook("stripe", "fake.paid"))
        assert exc_info.value.code == "PROVIDER_NOT_CONFIGURED"

    async def test_builtin_event_maps_do_not_leak_between_providers(self):
        from kirak.payments.services.stripe import StripeProvider
        from kirak.payments.services.stripe_connect import StripeConnectProvider
        assert "account.updated" not in StripeProvider.EVENT_MAP
        assert "invoice.payment_succeeded" not in StripeConnectProvider.EVENT_MAP


class TestConnectLookup:
    def test_first_stripe_connect_instance_is_used(self):
        module = _payments(
            {"main": {"type": "fake"}, "platform": {"type": "stripe_connect"}}, default="main",
        )
        assert module._providers.names_of_type("stripe_connect") == ["platform"]

    async def test_no_connect_instance_configured(self):
        module = _payments({"main": {"type": "fake"}})
        with as_system(), pytest.raises(KirakException) as exc_info:
            await module.onboard_merchant({"user_id": "u1"})
        assert exc_info.value.code == "PROVIDER_NOT_CONFIGURED"

    async def test_explicit_provider_param_overrides_lookup(self):
        class FakeConnect(_FakeProvider):
            TYPE_NAME = "stripe_connect"
            async def create_merchant_account(self, params):
                return create_success_response(data={"served_by": self.instance_name})

        module = _payments({"main": {"type": "fake"}, "acct": {"type": "fakeconnect"}})
        module.register_provider("fakeconnect", FakeConnect)
        with as_system():
            result = await module.onboard_merchant({"user_id": "u1", "provider": "acct"})
        assert result["data"]["served_by"] == "acct"

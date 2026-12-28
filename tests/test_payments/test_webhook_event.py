"""after_webhook is the one webhook hook; it carries a provider-neutral event name."""
from types import SimpleNamespace

import pytest

from kirak.core.context import get_user_context, set_request_context, set_user_context
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException
from kirak.payments.operations.webhook import neutral_event
from kirak.payments.payments import Payments


class _Provider:
    def __init__(self, event_type, event_map, already_processed=False):
        self.EVENT_MAP = event_map
        self._event_type = event_type
        self._already = already_processed
        self.seen = []

    async def handle_webhook(self, params):
        self.seen.append(params)
        data = {"event_type": self._event_type}
        if self._already:
            data["already_processed"] = True
        return create_success_response(data=data)


def _module(provider):
    module = Payments()
    module._get_provider = lambda name=None: provider
    return module


PARAMS = {"service": "acme", "payload": b"{}", "signature": "s"}


class TestNeutralEvent:
    def test_drops_the_after_prefix(self):
        assert neutral_event("after_payment_completed") == "payment_completed"

    def test_accepts_a_name_without_the_prefix(self):
        assert neutral_event("payment_completed") == "payment_completed"

    def test_none_stays_none(self):
        assert neutral_event(None) is None
        assert neutral_event("") is None


class TestWebhookEvent:
    async def test_after_webhook_gets_the_neutral_event(self):
        module = _module(_Provider("acme.paid", {"acme.paid": "after_payment_completed"}))
        seen = []

        async def hook(result):
            seen.append(result["data"])
            return result

        module.hooks["payments"] = {"after_webhook": [hook]}
        result = await module.handle_webhook(dict(PARAMS))
        assert seen[0]["event"] == "payment_completed"
        assert seen[0]["event_type"] == "acme.paid"
        assert result["data"]["event"] == "payment_completed"

    async def test_an_unmapped_event_has_no_neutral_name_but_keeps_the_raw_type(self):
        module = _module(_Provider("acme.other", {"acme.paid": "after_payment_completed"}))
        result = await module.handle_webhook(dict(PARAMS))
        assert result["data"]["event"] is None
        assert result["data"]["event_type"] == "acme.other"

    async def test_a_repeat_delivery_reports_no_event(self):
        module = _module(_Provider("acme.paid", {"acme.paid": "after_payment_completed"}, already_processed=True))
        result = await module.handle_webhook(dict(PARAMS))
        assert result["data"]["event"] is None
        assert result["data"]["already_processed"] is True

    async def test_an_outside_provider_can_name_its_own_events(self):
        module = _module(_Provider("acme.dispute", {"acme.dispute": "dispute_created"}))
        result = await module.handle_webhook(dict(PARAMS))
        assert result["data"]["event"] == "dispute_created"

    async def test_the_named_hooks_no_longer_fire(self):
        module = _module(_Provider("acme.paid", {"acme.paid": "after_payment_completed"}))
        fired = []

        async def old_hook(result):
            fired.append("after_payment_completed")
            return result

        module.hooks["payments"] = {"after_payment_completed": [old_hook]}
        await module.handle_webhook(dict(PARAMS))
        assert fired == []

    async def test_before_webhook_sees_the_raw_unverified_params(self):
        provider = _Provider("acme.paid", {})
        module = _module(provider)
        seen = []

        async def hook(payload):
            seen.append(payload["payload"])
            return payload

        module.hooks["payments"] = {"before_webhook": [hook]}
        await module.handle_webhook(dict(PARAMS))
        assert seen == [b"{}"]

    async def test_missing_params_and_service_are_400s(self):
        module = _module(_Provider("x", {}))
        with pytest.raises(KirakException) as ei:
            await module.handle_webhook(None)
        assert ei.value.code == "MISSING_PARAMS"
        with pytest.raises(KirakException) as ei:
            await module.handle_webhook({"payload": b"{}"})
        assert ei.value.code == "VALIDATION_ERROR"  # service is required (OPS-VAL)


class _ConnectFake:
    def __init__(self):
        self.fee_calls = []

    async def update_merchant_fee(self, params):
        self.fee_calls.append(dict(params))
        return create_success_response(data={})


class TestWebhookHooksRunAsSystem:
    async def test_after_webhook_hooks_run_as_the_system_user(self):
        module = _module(_Provider("acme.paid", {"acme.paid": "payment_completed"}))
        roles = []

        async def hook(result):
            roles.append((get_user_context() or {}).get("role"))
            return result

        module.hooks["payments"] = {"after_webhook": [hook]}
        set_request_context(SimpleNamespace(headers={}))
        try:
            await module.handle_webhook(dict(PARAMS))
        finally:
            set_request_context(None)
            set_user_context(None)
        assert roles == ["system"]

    async def test_a_hook_can_call_a_payment_operation_from_inside_the_webhook(self):
        """A merchant becomes a paid user from a subscription webhook hook."""
        module = _module(_Provider("acme.renewed", {"acme.renewed": "subscription_renewed"}))
        connect = _ConnectFake()
        module._get_connect_provider = lambda params: connect

        async def hook(result):
            if result["data"]["event"] == "subscription_renewed":
                await module.update_merchant_fee({"user_id": "7", "platform_fee_percent": 5})
            return result

        module.hooks["payments"] = {"after_webhook": [hook]}
        set_request_context(SimpleNamespace(headers={}))
        try:
            await module.handle_webhook(dict(PARAMS))
        finally:
            set_request_context(None)
            set_user_context(None)
        assert connect.fee_calls == [{"user_id": "7", "platform_fee_percent": 5}]

    async def test_before_webhook_and_the_provider_do_not_run_as_system(self):
        module = _module(_Provider("x", {}))
        roles = []

        async def hook(payload):
            roles.append((get_user_context() or {}).get("role"))
            return payload

        module.hooks["payments"] = {"before_webhook": [hook]}
        set_request_context(SimpleNamespace(headers={}))
        try:
            await module.handle_webhook(dict(PARAMS))
        finally:
            set_request_context(None)
            set_user_context(None)
        assert roles == ["guest"]

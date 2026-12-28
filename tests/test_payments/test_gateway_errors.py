# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A failed gateway call leaves Kirak in one shape: the provider's code, 400 when
the gateway refused the caller's input, 502 when it failed or refused Kirak's
credentials, a fixed message and details.kind -- never the gateway's own text."""
import importlib
from types import SimpleNamespace

import httpx
import pytest

from kirak.core import http
from kirak.core.exceptions import KirakException
from kirak.core.http import GatewayError, GatewayUnavailable
from kirak.core.manifest import PaymentsManifest
from kirak.payments.payments import Payments
from kirak.payments.providers.base import PaymentProvider
from kirak.payments.utils.constants import GATEWAY_RETRY
from tests.test_payments.conftest import FakeCrud

PAYMENT = {"user_id": "1", "amount": 1000, "currency": "USD", "name": "Pro", "type": "one_time"}
SECRET_TEXT = "Invalid API Key provided: sk_test_****abcd"


class _Provider(PaymentProvider):
    TYPE_NAME = "fake"

    def __init__(self, error):
        super().__init__({"name": "main"})
        self.error = error

    async def initiate_payment(self, params):
        raise self._gateway_error("FAKE_ERROR", self.error)

    async def verify_payment(self, params): ...
    async def refund_payment(self, params): ...
    async def handle_webhook(self, params): ...


class _HttpStatusError(Exception):
    def __init__(self, message, http_status):
        super().__init__(message)
        self.http_status = http_status


def _module(provider):
    manifest = SimpleNamespace(payments=PaymentsManifest(require_auth=False))
    module = Payments(kirak=FakeCrud(), kirak_instance=SimpleNamespace(manifest=manifest))
    provider.payments = module
    module._get_provider = lambda name=None: provider
    return module


class TestPublicShape:
    @pytest.mark.parametrize("error, status, kind", [
        (_HttpStatusError("No such price", 400), 400, "rejected"),
        (_HttpStatusError(SECRET_TEXT, 401), 502, "unavailable"),
        (_HttpStatusError("server error", 500), 502, "unavailable"),
        (ConnectionRefusedError("[WinError 10061] connection refused"), 502, "unavailable"),
        (TimeoutError("timed out"), 502, "unavailable"),
    ])
    async def test_status_and_kind_say_whose_fault_it_is(self, error, status, kind):
        provider = _Provider(error)
        provider.GATEWAY_FAILURES = (_HttpStatusError,)
        with pytest.raises(KirakException) as ei:
            await _module(provider).initiate_payment(dict(PAYMENT))
        assert (ei.value.code, ei.value.status_code, ei.value.details["kind"]) == ("FAKE_ERROR", status, kind)
        assert str(error) not in ei.value.message
        assert "body" not in ei.value.details

    async def test_a_bug_is_500_without_its_text(self):
        provider = _Provider(KeyError("internal_field"))
        with pytest.raises(KirakException) as ei:
            await _module(provider).initiate_payment(dict(PAYMENT))
        assert (ei.value.status_code, ei.value.details) == (500, {"kind": "unexpected"})
        assert "internal_field" not in ei.value.message


class TestGatewayRequest:
    async def _call(self, status, body):
        transport = httpx.MockTransport(lambda request: httpx.Response(status, json=body))
        async with httpx.AsyncClient(transport=transport) as client:
            await http.request_json(client, "POST", "https://gw.example/x", error_code="FAKE")

    async def test_a_refused_request_is_rejected_with_the_gateways_short_reason(self):
        with pytest.raises(GatewayError) as ei:
            await self._call(400, {"error": {"code": "bad", "detail": "Currency not supported"}, "request_id": "r1"})
        public = ei.value.public()
        assert (public.status_code, public.details) == (400, {"kind": "rejected", "reason": "Currency not supported"})

    async def test_refused_credentials_are_unavailable(self):
        """A bad key is a configuration problem, not the caller's (Paddle answered 400)."""
        with pytest.raises(GatewayError) as ei:
            await self._call(401, {"error": {"detail": "authentication failed"}})
        assert (ei.value.public().status_code, ei.value.kind) == (502, "unavailable")


class TestGatewayRetry:
    """GATEWAY_RETRY: a gateway read is retried once; a long Retry-After fails fast (outcome unknown)."""

    @pytest.fixture
    def sleeps(self, monkeypatch):
        waited = []

        async def fake_sleep(seconds):
            waited.append(seconds)

        monkeypatch.setattr(http, "_sleep", fake_sleep)
        return waited

    async def _get(self, *responses):
        answers = list(responses)
        sent = []

        def handler(request):
            sent.append(request)
            return answers.pop(0)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            body = await http.request_json(client, "GET", "https://gw.example/x", error_code="FAKE", **GATEWAY_RETRY)
        return body, sent

    async def test_a_read_is_retried_once(self, sleeps):
        body, sent = await self._get(httpx.Response(503), httpx.Response(200, json={"ok": True}))
        assert body == {"ok": True} and len(sent) == 2 and sleeps == [1.0]

    async def test_a_second_failure_is_unavailable(self, sleeps):
        with pytest.raises(GatewayUnavailable):
            await self._get(httpx.Response(503), httpx.Response(503))

    async def test_a_long_retry_after_is_not_waited_for(self, sleeps):
        with pytest.raises(GatewayUnavailable):
            await self._get(httpx.Response(429, headers={"retry-after": "30"}))
        assert sleeps == []


class TestGatewayHosts:
    """Each REST provider's client sends only to its own gateway host."""

    @pytest.mark.parametrize("module", ["airwallex", "flutterwave_payments", "mercadopago", "omise",
                                        "paddle_payments", "paypal_payments", "paystack_payments", "telr", "xendit"])
    async def test_another_host_is_refused_before_sending(self, module):
        tests = importlib.import_module(f"tests.test_payments.test_{module}")
        provider = tests._provider(FakeCrud())
        with pytest.raises(http.HostNotAllowed):
            await provider._http.get("https://evil.example.net/steal")
        await provider._http.aclose()


class TestProviderListing:
    async def test_an_instance_that_cannot_load_is_listed_with_its_error(self):
        """One broken instance must not hide the ones that work."""
        working = _Provider(None)

        def get(name=None):
            if name == "broken":
                raise KirakException("No module named 'stripe'", code="PROVIDER_IMPORT_ERROR", status_code=500)
            return working

        module = _module(working)
        module._get_provider = get
        module._providers = SimpleNamespace(names=["main", "broken"])
        providers = module.list_provider_capabilities()["data"]["providers"]
        assert providers[0]["name"] == "main" and "error" not in providers[0]
        assert providers[1] == {"name": "broken", "type": None, "capabilities": [], "error": "PROVIDER_IMPORT_ERROR"}


class TestConnectProviderType:
    async def test_a_connect_operation_refuses_another_instance_type(self):
        """A plain Stripe instance ran an ordinary checkout, the merchant got nothing."""
        provider = _Provider(None)
        provider.TYPE_NAME = "stripe"
        module = _module(provider)
        with pytest.raises(KirakException) as ei:
            module._get_connect_provider({"provider": "main"})
        assert (ei.value.code, ei.value.status_code) == ("NOT_A_CONNECT_PROVIDER", 400)

    async def test_a_connect_instance_is_accepted(self):
        provider = _Provider(None)
        provider.TYPE_NAME = "stripe_connect"
        assert _module(provider)._get_connect_provider({"provider": "main"}) is provider

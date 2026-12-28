# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Credential checks of the payment providers: which request each makes, how the answers are
classified, test-mode keys, and that no secret leaves in a result. No network is used."""
import base64

import httpx
import pytest

pytest.importorskip("square", reason="square SDK not installed")

from kirak.core import provider_check as pc
from tests.test_payments.test_stripe_http import mock_transport

from kirak.payments.services.airwallex import AirwallexProvider
from kirak.payments.services.flutterwave import FlutterwaveProvider
from kirak.payments.services.mercadopago import MercadoPagoProvider
from kirak.payments.services.omise import OmiseProvider
from kirak.payments.services.paddle import PaddleProvider
from kirak.payments.services.paypal import PayPalProvider
from kirak.payments.services.paystack import PaystackProvider
from kirak.payments.services.razorpay import RazorpayProvider
from kirak.payments.services.square import SquareProvider
from kirak.payments.services.stripe import StripeProvider
from kirak.payments.services.stripe_connect import StripeConnectProvider
from kirak.payments.services.telr import TelrProvider
from kirak.payments.services.xendit import XenditProvider

SECRET = "0123456789abcdefSECRET"


def _json(status, body=None, **kwargs):
    return httpx.Response(status, json=body if body is not None else {}, **kwargs)


def _basic(request):
    return base64.b64decode(request.headers["Authorization"].split(" ", 1)[1]).decode()


# One row per provider that checks over plain HTTP:
# (class, config, method, url, how the credentials are sent, expected test mode)
HTTP_PROVIDERS = [
    pytest.param(RazorpayProvider, {"key_id": "rzp_test_abc", "key_secret": SECRET},
                 "GET", "https://api.razorpay.com/v1/payments?count=1", ("basic", f"rzp_test_abc:{SECRET}"), "test",
                 id="razorpay"),
    pytest.param(PaddleProvider, {"api_key": SECRET},
                 "GET", "https://sandbox-api.paddle.com/event-types", ("bearer", SECRET), "test", id="paddle"),
    pytest.param(PaystackProvider, {"secret_key": f"sk_live_{SECRET}", "environment": "live"},
                 "GET", "https://api.paystack.co/balance", ("bearer", f"sk_live_{SECRET}"), "live", id="paystack"),
    pytest.param(FlutterwaveProvider, {"secret_key": f"FLWSECK_TEST-{SECRET}", "secret_hash": "h"},
                 "GET", "https://api.flutterwave.com/v3/balances", ("bearer", f"FLWSECK_TEST-{SECRET}"), "test",
                 id="flutterwave"),
    pytest.param(MercadoPagoProvider, {"access_token": f"APP_USR-{SECRET}", "webhook_secret": "w",
                                       "environment": "production"},
                 "GET", "https://api.mercadopago.com/users/me", ("bearer", f"APP_USR-{SECRET}"), "live",
                 id="mercadopago"),
    pytest.param(XenditProvider, {"secret_key": f"xnd_development_{SECRET}", "callback_token": "t"},
                 "GET", "https://api.xendit.co/balance", ("basic", f"xnd_development_{SECRET}:"), "test", id="xendit"),
    pytest.param(OmiseProvider, {"secret_key": f"skey_test_{SECRET}"},
                 "GET", "https://api.omise.co/account", ("basic", f"skey_test_{SECRET}:"), "test", id="omise"),
    pytest.param(AirwallexProvider, {"client_id": "client-1", "api_key": SECRET, "webhook_secret": "w"},
                 "POST", "https://api-demo.airwallex.com/api/v1/authentication/login", ("x-api-key", SECRET), "test",
                 id="airwallex"),
    pytest.param(SquareProvider, {"access_token": SECRET, "location_id": "L1", "environment": "production"},
                 "GET", "https://connect.squareup.com/v2/locations/L1", ("bearer", SECRET), "live", id="square"),
]


class TestHttpProviders:
    @pytest.mark.parametrize("cls,config,method,url,credential,mode", HTTP_PROVIDERS)
    async def test_request_and_ok(self, check_http, cls, config, method, url, credential, mode):
        requests = check_http(lambda request: _json(200, {"access_token": "tok"}))
        result = await cls(config).check()
        assert (requests[0].method, str(requests[0].url)) == (method, url)
        kind, value = credential
        if kind == "basic":
            assert _basic(requests[0]) == value
        elif kind == "bearer":
            assert requests[0].headers["Authorization"] == f"Bearer {value}"
        else:
            assert requests[0].headers[kind] == value
        assert result.status == (pc.WARNING if mode == "test" else pc.OK)
        assert result.detail["mode"] == mode

    @pytest.mark.parametrize("cls,config,method,url,credential,mode", HTTP_PROVIDERS)
    async def test_rejected_credentials(self, check_http, cls, config, method, url, credential, mode):
        check_http(lambda request: _json(401, {"error": {"code": "unauthorized", "message": f"bad key {SECRET}"}}))
        result = await cls(config).check()
        assert (result.status, result.code) == (pc.FAILED, pc.CREDENTIALS_INVALID)
        assert SECRET not in repr(result)

    @pytest.mark.parametrize("cls,config,method,url,credential,mode",
                             [p for p in HTTP_PROVIDERS if p.id != "square"])
    async def test_a_404_from_an_account_endpoint_is_inconclusive(self, check_http, cls, config, method, url,
                                                                    credential, mode):
        check_http(lambda request: _json(404))
        assert (await cls(config).check()).code == pc.CHECK_INCONCLUSIVE

    @pytest.mark.parametrize("cls,config,method,url,credential,mode", HTTP_PROVIDERS)
    async def test_offline_only(self, check_http, cls, config, method, url, credential, mode):
        requests = check_http(lambda request: _json(200))
        result = await cls(config).check(live=False)
        assert (result.layer, result.detail["mode"], requests) == (pc.OFFLINE, mode, [])


class TestSquare:
    async def test_unknown_location(self, check_http):
        check_http(lambda request: _json(404, {"errors": [{"code": "NOT_FOUND"}]}))
        result = await SquareProvider({"access_token": SECRET, "location_id": "L9"}).check()
        assert (result.code, "L9" in result.message) == (pc.RESOURCE_NOT_FOUND, True)

    async def test_sandbox_host(self, check_http):
        requests = check_http(lambda request: _json(200))
        await SquareProvider({"access_token": SECRET, "location_id": "L1"}).check()
        assert requests[0].url.host == "connect.squareupsandbox.com"


class TestRazorpay:
    async def test_malformed_key_id(self):
        result = await RazorpayProvider({"key_id": "abc", "key_secret": SECRET}).check()
        assert (result.code, result.layer) == (pc.CREDENTIALS_MALFORMED, pc.OFFLINE)


class TestPayPal:
    def _provider(self, **config):
        return PayPalProvider({"client_id": "cid", "client_secret": SECRET, "webhook_id": "WH-1", **config})

    async def test_token_then_webhook(self, check_http):
        def handler(request):
            if request.url.path == "/v1/oauth2/token":
                return _json(200, {"access_token": "tok-123"})
            return _json(200, {"id": "WH-1"})
        requests = check_http(handler)
        result = await self._provider(environment="live").check()
        assert result.status == pc.OK
        token, webhook = requests
        assert (token.method, str(token.url)) == ("POST", "https://api-m.paypal.com/v1/oauth2/token")
        assert token.content == b"grant_type=client_credentials"
        assert _basic(token) == f"cid:{SECRET}"
        assert str(webhook.url) == "https://api-m.paypal.com/v1/notifications/webhooks/WH-1"
        assert webhook.headers["Authorization"] == "Bearer tok-123"

    async def test_webhook_of_another_app(self, check_http):
        check_http(lambda request: _json(200, {"access_token": "t"}) if "oauth2" in request.url.path
                   else _json(404, {"name": "INVALID_RESOURCE_ID"}))
        result = await self._provider().check()
        assert (result.status, result.code) == (pc.FAILED, pc.RESOURCE_NOT_FOUND)

    async def test_no_webhook_id(self, check_http):
        requests = check_http(lambda request: _json(200, {"access_token": "t"}))
        result = await self._provider(webhook_id="").check()
        assert (result.status, len(requests)) == (pc.WARNING, 1)   # sandbox: test mode


class TestTelr:
    def _provider(self, **config):
        return TelrProvider({"auth_key": SECRET, "advice_secret": "a", "store_id": "12345",
                             "success_url": "https://shop.example.com/done", **config})

    async def test_no_live_check(self, check_http):
        requests = check_http(lambda request: _json(200))
        result = await self._provider().check()
        assert (result.status, result.code, requests) == (pc.UNVERIFIED, pc.CHECK_NOT_SUPPORTED, [])

    async def test_offline_reports_the_mode(self):
        assert (await self._provider().check(live=False)).code == pc.TEST_MODE_KEY
        assert (await self._provider(environment="live").check(live=False)).status == pc.OK


class TestStripe:
    """The live check is one read-only GET, so these drive it over the wire: the status Stripe
    answers with is what decides the result (stripe_check.check_call)."""

    @pytest.fixture(params=[(StripeProvider, "/v1/balance"), (StripeConnectProvider, "/v1/account")],
                    ids=["stripe", "connect"])
    def stripe_case(self, request):
        cls, path = request.param
        calls = []

        def use(answer=None):
            def handler(http_request):
                calls.append(http_request)
                if isinstance(answer, Exception):
                    raise answer
                return answer or httpx.Response(200, json={})
            return calls, mock_transport(handler)

        return cls, path, use

    async def test_ok_and_mode(self, stripe_case):
        cls, path, use = stripe_case
        calls, transport = use()
        with transport:
            live = await cls({"secret_key": f"sk_live_{SECRET}"}).check()
            test = await cls({"secret_key": f"rk_test_{SECRET}"}).check()
        assert (live.status, live.detail["mode"]) == (pc.OK, "live")
        assert (test.status, test.code) == (pc.WARNING, pc.TEST_MODE_KEY)
        assert calls[0].url.path == path
        assert calls[0].headers["Authorization"] == f"Bearer sk_live_{SECRET}"

    @pytest.mark.parametrize("answer,status,code", [
        (httpx.Response(401, json={"error": {"code": "api_key_expired"}}), pc.FAILED, pc.CREDENTIALS_INVALID),
        # A restricted key missing this one permission.
        (httpx.Response(403, json={"error": {"code": "permission_error"}}), pc.WARNING, pc.PERMISSION_DENIED),
        (httpx.ConnectError("no route"), pc.FAILED, pc.PROVIDER_UNREACHABLE),
        (httpx.Response(429, json={"error": {"code": "rate_limit"}}), pc.UNVERIFIED, pc.CHECK_INCONCLUSIVE),
    ])
    async def test_errors(self, stripe_case, answer, status, code):
        cls, path, use = stripe_case
        _, transport = use(answer)
        with transport:
            result = await cls({"secret_key": f"sk_live_{SECRET}"}).check()
        assert (result.status, result.code) == (status, code)

    @pytest.mark.parametrize("config", [
        {"secret_key": f"pk_live_{SECRET}"},
        {"secret_key": SECRET},
        {"secret_key": f"sk_live_{SECRET}", "webhook_secret": "not-a-whsec"},
    ])
    async def test_malformed_offline(self, stripe_case, config):
        cls, path, use = stripe_case
        calls, transport = use()
        with transport:
            result = await cls(config).check()
        assert (result.code, result.layer, calls) == (pc.CREDENTIALS_MALFORMED, pc.OFFLINE, [])

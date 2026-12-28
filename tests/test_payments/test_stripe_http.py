# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The Stripe provider works with the `stripe` package absent, as it is on a free Worker.

This is the guard for the whole HTTP migration and it stays after it: on Cloudflare's free tier
importing the SDK costs about 2,500 ms of CPU and the request is killed before it runs, so a single
module-scope `import stripe` left anywhere in the provider brings the bug back whatever else the
code does.

The SDK is blocked by putting None in sys.modules, which is what Python itself does for a module
that failed to import: `import stripe` then raises ImportError. The provider modules are dropped
from the cache first so they are imported fresh under that block, and everything is restored after.

Requests are answered by an httpx.MockTransport, injected into kirak.core.http.client so the host
allowlist and the User-Agent still apply: only the socket is replaced, not Kirak's own checks.
"""
import contextlib
import hashlib
import hmac
import importlib
import json
import sys
import time
from unittest.mock import patch

import httpx
import pytest

from kirak.core import http
from kirak.core.exceptions import KirakException

SECRET_KEY = "sk_test_" + "0" * 24
WEBHOOK_SECRET = "whsec_" + "0" * 32
# Imported fresh inside sdk_absent(); stripe_api is left out so a missing file cannot be
# mistaken for the SDK leaking back in.
PROVIDER_MODULES = (
    "kirak.payments.services.stripe_check",
    "kirak.payments.services.stripe_methods",
    "kirak.payments.services.stripe",
    "kirak.payments.services.stripe_connect",
)


@contextlib.contextmanager
def sdk_absent():
    """The four provider modules, imported as a Worker imports them: with no stripe package."""
    blocked = [name for name in sys.modules if name == "stripe" or name.startswith("stripe.")]
    saved = {name: sys.modules[name] for name in blocked + list(PROVIDER_MODULES) if name in sys.modules}
    for name in saved:
        del sys.modules[name]
    sys.modules["stripe"] = None
    try:
        yield
    finally:
        del sys.modules["stripe"]
        for name in PROVIDER_MODULES:
            sys.modules.pop(name, None)
        sys.modules.update(saved)


def mock_transport(handler):
    """kirak.core.http.client, with the handler answering instead of the network."""
    build = http.client

    def client(**kwargs):
        return build(**{**kwargs, "transport": httpx.MockTransport(handler)})

    return patch.object(http, "client", client)


def signed(payload: bytes, secret: str = WEBHOOK_SECRET, timestamp: str = "") -> str:
    """A Stripe-Signature header: t=<ts>,v1=<hex HMAC-SHA256 of "<ts>.<payload>">."""
    timestamp = timestamp or str(int(time.time()))
    digest = hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode("utf-8") + payload,
                      hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


def build_provider():
    """A real StripeProvider, built by its own __init__: construction must need no SDK either."""
    module = importlib.import_module("kirak.payments.services.stripe")
    return module.StripeProvider({"secret_key": SECRET_KEY, "webhook_secret": WEBHOOK_SECRET})


class TestImportsWithoutTheSdk:
    def test_every_provider_module_imports(self):
        with sdk_absent():
            with pytest.raises(ImportError):
                importlib.import_module("stripe")
            for name in PROVIDER_MODULES:
                importlib.import_module(name)

    def test_the_provider_can_be_built(self):
        with sdk_absent():
            provider = build_provider()
        assert provider.TYPE_NAME == "stripe"
        assert provider.webhook_secret == WEBHOOK_SECRET


class TestCallsStripeOverHttp:
    async def test_verify_payment_sends_a_signed_rest_request(self):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={"id": "pi_123", "status": "succeeded"})

        with sdk_absent(), mock_transport(handler):
            provider = build_provider()
            result = await provider.verify_payment({"payment_id": "pi_123"})

        assert len(seen) == 1
        request = seen[0]
        assert request.method == "GET"
        assert str(request.url) == "https://api.stripe.com/v1/payment_intents/pi_123"
        assert request.headers["authorization"] == f"Bearer {SECRET_KEY}"
        # Pinned by us, not left to whichever SDK version happens to be installed.
        assert request.headers["stripe-version"]
        assert result["status"] == "success"
        assert result["data"]["status"] == "succeeded"

    async def test_a_refusal_becomes_a_kirak_exception(self):
        def handler(request):
            return httpx.Response(404, json={"error": {"type": "invalid_request_error",
                                                       "message": "No such payment_intent"}})

        with sdk_absent(), mock_transport(handler):
            provider = build_provider()
            with pytest.raises(KirakException) as raised:
                await provider.verify_payment({"payment_id": "pi_missing"})

        assert raised.value.status_code == 400
        assert "No such payment_intent" not in str(raised.value.public().message)


class TestVerifiesWebhooksWithoutTheSdk:
    async def test_a_signed_payload_is_accepted(self):
        payload = json.dumps({"id": "evt_1", "type": "checkout.session.completed",
                              "data": {"object": {"id": "cs_1"}}}).encode("utf-8")
        with sdk_absent():
            provider = build_provider()
            verified = await provider._verify_webhook(payload, signed(payload))
        assert verified["event"]["type"] == "checkout.session.completed"

    async def test_a_tampered_payload_is_refused(self):
        payload = json.dumps({"id": "evt_1", "type": "checkout.session.completed"}).encode("utf-8")
        header = signed(payload)
        with sdk_absent():
            provider = build_provider()
            with pytest.raises(KirakException) as raised:
                await provider._verify_webhook(payload + b" ", header)
        assert raised.value.code == "INVALID_WEBHOOK_SIGNATURE"

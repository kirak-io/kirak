# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The e-commerce profiles from the profile repo, run through the module against a fake provider that answers with
the shapes in the vendor's docs: a key header on a store-hash path (BigCommerce), a consumer key and secret as HTTP
Basic on the store's own host with base64-signed webhooks (WooCommerce), and an API-Key header (ShipStation).

Same harness as test_profile_batch2.py: the profiles are read from the repo checkout and copied into a project's
integrations/ folder, as an app would use them. Without the checkout the file is skipped."""
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path

import pytest

from kirak.core.webhooks import WebhookRejected, scheme_from_config, verify_signature
from tests.test_integrations.test_connect_flow import (  # noqa: F401  (fixtures)
    env, make_module, provider, user_context,
)
from tests.test_integrations.test_profile_batch2 import _basic, _module, _sent

CORE = Path(__file__).resolve().parents[2]
PROFILES = Path(os.environ.get("KIRAK_PROFILES_PATH") or CORE.parent / "kirak-integration-profiles") / "profiles"
BATCH = ["bigcommerce", "shipstation", "woocommerce"]

pytestmark = pytest.mark.skipif(not all((PROFILES / n / "profile.json").is_file() for n in BATCH),
                                reason=f"the profile repo is not checked out at {PROFILES.parent}")


def _key_module(env, monkeypatch, name, settings=None):
    monkeypatch.setenv(f"KIRAK_INTEGRATION_{name.upper()}_API_KEY", "the-key")
    return _module(env, monkeypatch, name, {"key_owner": "app", "settings": settings or {}}, profile_type="api_key")


async def test_bigcommerce_sends_the_token_on_the_store_path(env, provider, user_context, monkeypatch):
    module = _key_module(env, monkeypatch, "bigcommerce", {"store_hash": "g5cd38"})
    provider.answers["/stores/g5cd38/v2/store"] = (200, {"id": "g5cd38", "name": "Acme"})
    await module.get("bigcommerce", "/v2/store")
    call = _sent(provider, "/stores/g5cd38/v2/store")
    assert call.url.host == "api.bigcommerce.com" and call.headers["x-auth-token"] == "the-key"


async def test_woocommerce_uses_basic_on_the_store_host(env, provider, user_context, monkeypatch):
    module = _key_module(env, monkeypatch, "woocommerce", {"store_host": "shop.example.com",
                                                           "consumer_key": "ck_abc123"})
    provider.answers["/wp-json/wc/v3/orders"] = (200, [])
    await module.get("woocommerce", "/orders")
    call = _sent(provider, "/wp-json/wc/v3/orders")
    assert call.url.host == "shop.example.com" and _basic(call) == "ck_abc123:the-key"


def test_woocommerce_webhooks_are_base64_hmac_of_the_body():
    profile = json.loads((PROFILES / "woocommerce" / "profile.json").read_text(encoding="utf-8"))
    scheme = scheme_from_config(profile["webhooks"]["signature"])
    body = b'{"id": 1, "status": "processing"}'
    sig = base64.b64encode(hmac.new(b"wh-secret", body, hashlib.sha256).digest()).decode()
    url = "https://kirak.example/integrations/woocommerce/webhooks"
    verify_signature(scheme, secret="wh-secret", headers={"X-WC-Webhook-Signature": sig}, body=body, method="POST",
                     url=url)
    with pytest.raises(WebhookRejected):
        verify_signature(scheme, secret="wh-secret", headers={"X-WC-Webhook-Signature": sig}, body=body + b" ",
                         method="POST", url=url)


async def test_shipstation_sends_the_api_key_header(env, provider, user_context, monkeypatch):
    module = _key_module(env, monkeypatch, "shipstation")
    provider.answers["/v2/warehouses"] = (200, {"warehouses": []})
    await module.get("shipstation", "/warehouses")
    call = _sent(provider, "/v2/warehouses")
    assert call.url.host == "api.shipstation.com" and call.headers["api-key"] == "the-key"

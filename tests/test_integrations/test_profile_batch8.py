# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The sales profiles from the profile repo, run through the module against a fake provider that answers with the
shapes in the vendor's docs: a per-customer API host from the token response (Gong), the account from the token
response (Close), an authorize URL that is a hash route (Apollo), a JSON token request (Salesloft), no scope in the
authorize request (Attio), and a key with a fixed prefix on a per-account host (Freshsales).

Same harness as test_profile_batch2.py: the profiles are read from the repo checkout and copied into a project's
integrations/ folder, as an app would use them. Without the checkout the file is skipped."""
import hashlib
import hmac
import json
import os
from pathlib import Path

import pytest

from kirak.core.webhooks import WebhookRejected, scheme_from_config, verify_signature
from tests.test_integrations.test_connect_flow import (  # noqa: F401  (fixtures)
    env, finish, make_module, open_link, provider, query, start, user_context,
)
from tests.test_integrations.test_profile_batch2 import TOKEN, _basic, _connect, _form, _module, _row, _sent

CORE = Path(__file__).resolve().parents[2]
PROFILES = Path(os.environ.get("KIRAK_PROFILES_PATH") or CORE.parent / "kirak-integration-profiles") / "profiles"
BATCH = ["apollo", "attio", "close", "freshsales", "gong", "highlevel", "outreach", "salesloft"]

pytestmark = pytest.mark.skipif(not all((PROFILES / n / "profile.json").is_file() for n in BATCH),
                                reason=f"the profile repo is not checked out at {PROFILES.parent}")

SECRET = "hook-secret-for-tests"


def _scheme(name):
    profile = json.loads((PROFILES / name / "profile.json").read_text(encoding="utf-8"))
    return scheme_from_config(profile["webhooks"]["signature"])


class TestGong:
    async def test_calls_go_to_the_customers_own_host(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "gong")
        provider.answers["/oauth2/generate-customer-token"] = (200, {
            **TOKEN, "api_base_url_for_customer": "https://company-17.api.gong.io"})
        _, result = await _connect(module, "gong")
        assert result["status"] == "connected", json.dumps(result, default=str)
        assert _basic(_sent(provider, "/oauth2/generate-customer-token")) == "gong-client:gong-secret"
        provider.answers["/v2/users"] = (200, {"requestId": "r", "records": {}, "users": []})
        await module.get("gong", "/users")
        assert _sent(provider, "/v2/users").url.host == "company-17.api.gong.io"

    async def test_a_host_off_gong_fails_the_connect(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "gong")
        provider.answers["/oauth2/generate-customer-token"] = (200, {
            **TOKEN, "api_base_url_for_customer": "https://evil.example"})
        _, result = await _connect(module, "gong")
        assert result["status"] is None


class TestClose:
    async def test_the_account_comes_from_the_token(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "close")
        provider.answers["/oauth2/token/"] = (200, {**TOKEN, "scope": "all.full_access offline_access",
                                                    "organization_id": "orga_1", "user_id": "user_1"})
        opened, result = await _connect(module, "close")
        assert result["status"] == "connected", json.dumps(result, default=str)
        assert "scope=" not in opened["authorize_url"]
        form = _form(_sent(provider, "/oauth2/token/"))
        assert form["client_id"] == "close-client" and form["client_secret"] == "close-secret"
        assert _row(module)["account_id"] == "user_1"


class TestApollo:
    async def test_the_authorize_url_is_the_documented_hash_route(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "apollo")
        opened = await open_link(module, await start(module, name="apollo"), name="apollo")
        url = opened["authorize_url"]
        assert url.startswith("https://app.apollo.io/#/oauth/authorize?")
        assert "client_id=apollo-client" in url and "response_type=code" in url and "scope=read_user_profile" in url

    async def test_the_user_is_read_from_the_api_host(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "apollo")
        provider.answers["/api/v1/oauth/token"] = (200, {**TOKEN, "expires_in": 2592000})
        provider.answers["/api/v1/users/api_profile"] = (200, {"id": "u-9", "email": "ana@example.com"})
        state_link = await open_link(module, await start(module, name="apollo"), name="apollo")
        # The state sits in the hash route's query, so it is read from there.
        state = state_link["authorize_url"].split("state=", 1)[1].split("&", 1)[0]
        result = await finish(module, state, state_link["state_cookie"], name="apollo")
        assert result["status"] == "connected", json.dumps(result, default=str)
        lookup = _sent(provider, "/api/v1/users/api_profile")
        assert lookup.url.host == "api.apollo.io" and lookup.headers["authorization"] == "Bearer at-1"
        assert _row(module)["account_label"] == "ana@example.com"


class TestSalesloft:
    async def test_the_code_is_exchanged_as_json(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "salesloft")
        provider.answers["/oauth/token"] = (200, {**TOKEN, "expires_in": 7200})
        provider.answers["/v2/me"] = (200, {"data": {"id": 1, "name": "Benjamin Franklin",
                                                     "email": "fake@salesloft.com"}})
        _, result = await _connect(module, "salesloft")
        assert result["status"] == "connected", json.dumps(result, default=str)
        body = json.loads(_sent(provider, "/oauth/token").content)
        assert body["grant_type"] == "authorization_code" and body["client_secret"] == "salesloft-secret"
        assert _row(module)["account_label"] == "Benjamin Franklin (fake@salesloft.com)"


class TestAttio:
    async def test_the_workspace_is_who_connected(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "attio")
        provider.answers["/oauth/token"] = (200, {"access_token": "at-1", "token_type": "Bearer"})
        provider.answers["/v2/self"] = (200, {"active": True, "workspace_id": "ws-1", "workspace_name": "Acme"})
        opened, result = await _connect(module, "attio")
        assert result["status"] == "connected", json.dumps(result, default=str)
        assert "scope=" not in opened["authorize_url"]
        assert query(opened["authorize_url"], "code_challenge_method") == "S256"
        row = _row(module)
        assert row["account_id"] == "ws-1" and row["account_label"] == "Acme"


class TestFreshsales:
    async def test_the_key_goes_in_a_token_header_on_the_bundle_host(self, env, provider, user_context,
                                                                      monkeypatch):
        monkeypatch.setenv("KIRAK_INTEGRATION_FRESHSALES_API_KEY", "fs-key")
        module = _module(env, monkeypatch, "freshsales", {"key_owner": "app",
                                                          "settings": {"bundle_alias": "widgetz"}},
                         profile_type="api_key")
        provider.answers["/crm/sales/api/selector/owners"] = (200, {"users": []})
        await module.get("freshsales", "/selector/owners")
        call = _sent(provider, "/crm/sales/api/selector/owners")
        assert call.url.host == "widgetz.myfreshworks.com"
        assert call.headers["authorization"] == "Token token=fs-key"


class TestHighLevel:
    async def test_a_private_integration_token_is_a_bearer_with_the_version(self, env, provider, user_context,
                                                                             monkeypatch):
        monkeypatch.setenv("KIRAK_INTEGRATION_HIGHLEVEL_API_KEY", "pit-1")
        module = _module(env, monkeypatch, "highlevel", {"key_owner": "app"}, profile_type="api_key")
        provider.answers["/users/u-1"] = (200, {"id": "u-1", "name": "Ana"})
        await module.get("highlevel", "/users/u-1")
        call = _sent(provider, "/users/u-1")
        assert call.url.host == "services.leadconnectorhq.com"
        assert call.headers["authorization"] == "Bearer pit-1" and call.headers["version"] == "v3"


class TestWebhookSignatures:
    @pytest.mark.parametrize("name, header, digest", [
        ("attio", "Attio-Signature", hashlib.sha256),
        ("outreach", "Outreach-Webhook-Signature", hashlib.sha256),
        ("salesloft", "x-salesloft-signature", hashlib.sha1),
    ])
    def test_the_raw_body_is_signed_in_hex(self, name, header, digest):
        body = b'{"event": "created"}'
        sig = hmac.new(SECRET.encode(), body, digest).hexdigest()
        verify_signature(_scheme(name), secret=SECRET, headers={header: sig}, body=body, method="POST",
                         url="https://kirak.example/integrations/x/webhooks")
        with pytest.raises(WebhookRejected):
            verify_signature(_scheme(name), secret=SECRET, headers={header: sig}, body=body + b" ", method="POST",
                             url="https://kirak.example/integrations/x/webhooks")

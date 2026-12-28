# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The marketing profiles from the profile repo, run through the module against a fake provider that answers with
the shapes in the vendor's docs: Basic client auth with required PKCE and a revision header (Klaviyo), the client id
sent as client_key with comma scopes (TikTok), a comma-scoped Graph API sign-in with a hub.challenge handshake
(Meta), a regional key host (Customer.io), a per-account API host (ActiveCampaign), and Google OAuth for Google Ads.

Same harness as test_profile_batch2.py: the profiles are read from the repo checkout and copied into a project's
integrations/ folder, as an app would use them. Without the checkout the file is skipped."""
import hashlib
import hmac
import json
import os
import time
from pathlib import Path

import pytest

from kirak.core.webhooks import WebhookRejected, scheme_from_config, verify_signature
from tests.test_integrations.test_connect_flow import (  # noqa: F401  (fixtures)
    env, finish, make_module, open_link, provider, query, start, user_context,
)
from tests.test_integrations.test_profile_batch2 import TOKEN, _basic, _connect, _form, _module, _row, _sent

CORE = Path(__file__).resolve().parents[2]
PROFILES = Path(os.environ.get("KIRAK_PROFILES_PATH") or CORE.parent / "kirak-integration-profiles") / "profiles"
BATCH = ["activecampaign", "brevo", "customerio", "google-ads", "klaviyo", "meta", "tiktok"]

pytestmark = pytest.mark.skipif(not all((PROFILES / n / "profile.json").is_file() for n in BATCH),
                                reason=f"the profile repo is not checked out at {PROFILES.parent}")

SECRET = "hook-secret-for-tests"
URL = "https://kirak.example/integrations/x/webhooks"


def _scheme(name):
    profile = json.loads((PROFILES / name / "profile.json").read_text(encoding="utf-8"))
    return scheme_from_config(profile["webhooks"]["signature"])


class TestKlaviyo:
    async def test_basic_auth_pkce_and_the_revision_header(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "klaviyo")
        provider.answers["/oauth/token"] = (200, TOKEN)
        provider.answers["/api/accounts"] = (200, {"data": [{"type": "account", "id": "AbC123"}]})
        opened, result = await _connect(module, "klaviyo")
        assert result["status"] == "connected", json.dumps(result, default=str)
        assert query(opened["authorize_url"], "code_challenge_method") == "S256"
        exchange = _sent(provider, "/oauth/token")
        assert exchange.url.host == "a.klaviyo.com" and _basic(exchange) == "klaviyo-client:klaviyo-secret"
        lookup = _sent(provider, "/api/accounts")
        assert lookup.headers["revision"] == "2026-10-15"
        assert _row(module)["account_id"] == "AbC123"


class TestTikTok:
    async def test_the_client_id_goes_as_client_key(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "tiktok")
        provider.answers["/v2/oauth/token/"] = (200, {**TOKEN, "open_id": "o-1", "refresh_expires_in": 15552000})
        provider.answers["/v2/user/info/"] = (200, {"data": {"user": {"open_id": "o-1", "display_name": "Ana"}},
                                                    "error": {"code": "ok", "message": "", "log_id": "l"}})
        opened, result = await _connect(module, "tiktok")
        assert result["status"] == "connected", json.dumps(result, default=str)
        assert query(opened["authorize_url"], "client_key") == "tiktok-client"
        form = _form(_sent(provider, "/v2/oauth/token/"))
        assert form["client_key"] == "tiktok-client" and form["client_secret"] == "tiktok-secret"
        row = _row(module)
        assert row["account_id"] == "o-1" and row["account_label"] == "Ana"

    def test_the_webhook_signs_the_timestamp_and_the_body(self):
        stamp = str(int(time.time()))
        body = b'{"event": "authorization.removed"}'
        sig = hmac.new(SECRET.encode(), (stamp + "." + body.decode()).encode(), hashlib.sha256).hexdigest()
        header = {"TikTok-Signature": f"t={stamp},s={sig}"}
        verify_signature(_scheme("tiktok"), secret=SECRET, headers=header, body=body, method="POST", url=URL)
        with pytest.raises(WebhookRejected):
            verify_signature(_scheme("tiktok"), secret=SECRET, headers=header, body=body + b" ", method="POST",
                             url=URL)


class TestMeta:
    async def test_comma_scopes_and_the_user(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "meta", {"scope": ["pages_show_list", "ads_read"]})
        provider.answers["/v27.0/oauth/access_token"] = (200, {"access_token": "at-1", "token_type": "bearer",
                                                               "expires_in": 5183944})
        provider.answers["/v27.0/me"] = (200, {"id": "10", "name": "Ana"})
        opened, result = await _connect(module, "meta")
        assert result["status"] == "connected", json.dumps(result, default=str)
        assert query(opened["authorize_url"], "scope") == "pages_show_list,ads_read"
        assert _row(module)["account_label"] == "Ana"

    def test_the_webhook_is_signed_with_the_app_secret(self):
        body = b'{"object": "page", "entry": []}'
        sig = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
        verify_signature(_scheme("meta"), secret=SECRET, headers={"X-Hub-Signature-256": sig}, body=body,
                         method="POST", url=URL)


class TestKeys:
    async def test_customerio_takes_the_region_host(self, env, provider, user_context, monkeypatch):
        monkeypatch.setenv("KIRAK_INTEGRATION_CUSTOMERIO_API_KEY", "sk_eu_1")
        module = _module(env, monkeypatch, "customerio", {"key_owner": "app",
                                                          "settings": {"api_host": "api-eu.customer.io"}},
                         profile_type="api_key")
        provider.answers["/v1/workspaces"] = (200, {"workspaces": []})
        await module.get("customerio", "/workspaces")
        call = _sent(provider, "/v1/workspaces")
        assert call.url.host == "api-eu.customer.io" and call.headers["authorization"] == "Bearer sk_eu_1"

    async def test_activecampaign_uses_the_account_host(self, env, provider, user_context, monkeypatch):
        monkeypatch.setenv("KIRAK_INTEGRATION_ACTIVECAMPAIGN_API_KEY", "ac-key")
        module = _module(env, monkeypatch, "activecampaign",
                         {"key_owner": "app", "settings": {"api_host": "acme.api-us1.com"}}, profile_type="api_key")
        provider.answers["/api/3/contacts"] = (200, {"contacts": [], "meta": {"total": 0}})
        await module.get("activecampaign", "/contacts")
        call = _sent(provider, "/api/3/contacts")
        assert call.url.host == "acme.api-us1.com" and call.headers["api-token"] == "ac-key"


class TestOAuthConnects:
    async def test_brevo_reads_the_organization(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "brevo")
        provider.answers["/realms/partner/oauth/token"] = (200, TOKEN)
        provider.answers["/v3/account"] = (200, {"email": "a@example.com", "companyName": "Acme",
                                                 "organization_id": "org-1", "user_id": 5})
        _, result = await _connect(module, "brevo")
        assert result["status"] == "connected", json.dumps(result, default=str)
        row = _row(module)
        assert row["account_id"] == "org-1" and row["account_label"] == "Acme"

    async def test_google_ads_asks_for_offline_adwords(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "google-ads")
        provider.answers["/token"] = (200, TOKEN)
        opened, result = await _connect(module, "google-ads")
        assert result["status"] == "connected", json.dumps(result, default=str)
        assert query(opened["authorize_url"], "scope") == "https://www.googleapis.com/auth/adwords"
        assert query(opened["authorize_url"], "access_type") == "offline"

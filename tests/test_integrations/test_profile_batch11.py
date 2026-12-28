# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The documents, productivity, developer-tool and analytics profiles from the profile repo, run through the module
against a fake provider that answers with the shapes in the vendor's docs: accounts filtered from a sites list with
a required User-Agent (Basecamp), a fixed api-version query parameter (Azure DevOps), the account from the token
response (Sentry), Basic client auth with PKCE (Canva), a service account as HTTP Basic on a regional host
(Mixpanel), and webhook signatures listed as v1= parts (PagerDuty).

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
BATCH = ["amplitude", "azure-devops", "basecamp", "calcom", "canva", "clio", "dropbox-sign", "miro", "mixpanel",
         "pagerduty", "pandadoc", "segment", "sentry", "smartsheet"]

pytestmark = pytest.mark.skipif(not all((PROFILES / n / "profile.json").is_file() for n in BATCH),
                                reason=f"the profile repo is not checked out at {PROFILES.parent}")

AUTHZ = {"identity": {"id": 9999999, "email_address": "ana@example.com"}, "accounts": [
    {"product": "bcx", "id": 1, "name": "Old Basecamp 2", "href": "https://basecamp.com/1/api/v1"},
    {"product": "bc3", "id": 99999999, "name": "Acme", "href": "https://3.basecampapi.com/99999999"}]}


async def test_basecamp_uses_the_bc3_account_and_a_user_agent(env, provider, user_context, monkeypatch):
    module = _module(env, monkeypatch, "basecamp", {"settings": {"user_agent": "My App (dev@example.com)"}})
    provider.answers["/authorization/token"] = (200, {**TOKEN, "expires_in": 1209600})
    provider.answers["/authorization.json"] = (200, AUTHZ)
    _, result = await _connect(module, "basecamp")
    assert result["status"] == "connected", json.dumps(result, default=str)
    connection = (await module.connections("basecamp", user_id=7))[0]
    assert [s["id"] for s in connection["sites"]] == ["99999999"]
    assert _row(module)["account_label"] == "ana@example.com"
    provider.answers["/99999999/projects.json"] = (200, [])
    await module.get("basecamp", "/projects.json")
    call = _sent(provider, "/99999999/projects.json")
    assert call.url.host == "3.basecampapi.com" and call.headers["user-agent"] == "My App (dev@example.com)"


async def test_azure_devops_adds_the_api_version(env, provider, user_context, monkeypatch):
    module = _module(env, monkeypatch, "azure-devops", {"settings": {"organization": "acme"}})
    provider.answers["/organizations/oauth2/v2.0/token"] = (200, TOKEN)
    provider.answers["/_apis/profile/profiles/me"] = (200, {"id": "u-1", "displayName": "Ana"})
    opened, result = await _connect(module, "azure-devops")
    assert result["status"] == "connected", json.dumps(result, default=str)
    assert query(opened["authorize_url"], "scope") == (
        "499b84ac-1321-427f-aa17-267ca6975798/.default offline_access")
    provider.answers["/acme/_apis/projects"] = (200, {"value": []})
    await module.get("azure-devops", "/_apis/projects")
    call = _sent(provider, "/acme/_apis/projects")
    assert call.url.host == "dev.azure.com" and call.url.params["api-version"] == "7.1"


async def test_sentry_reads_the_user_from_the_token(env, provider, user_context, monkeypatch):
    module = _module(env, monkeypatch, "sentry")
    provider.answers["/oauth/token/"] = (200, {**TOKEN, "user": {"id": "42", "name": "Ana",
                                                                  "email": "ana@example.com"}})
    opened, result = await _connect(module, "sentry")
    assert result["status"] == "connected", json.dumps(result, default=str)
    assert query(opened["authorize_url"], "code_challenge_method") == "S256"
    row = _row(module)
    assert row["account_id"] == "42" and row["account_label"] == "ana@example.com"


async def test_canva_uses_basic_client_auth(env, provider, user_context, monkeypatch):
    module = _module(env, monkeypatch, "canva")
    provider.answers["/rest/v1/oauth/token"] = (200, {**TOKEN, "expires_in": 14400})
    provider.answers["/rest/v1/users/me"] = (200, {"team_user": {"user_id": "u-1", "team_id": "t-1"}})
    _, result = await _connect(module, "canva")
    assert result["status"] == "connected", json.dumps(result, default=str)
    assert _basic(_sent(provider, "/rest/v1/oauth/token")) == "canva-client:canva-secret"
    assert _row(module)["account_id"] == "u-1"


async def test_mixpanel_service_account_on_the_eu_host(env, provider, user_context, monkeypatch):
    monkeypatch.setenv("KIRAK_INTEGRATION_MIXPANEL_API_KEY", "sa-secret")
    module = _module(env, monkeypatch, "mixpanel", {"key_owner": "app", "settings": {
        "service_account_username": "svc.user", "api_host": "eu.mixpanel.com"}}, profile_type="api_key")
    provider.answers["/api/app/me"] = (200, {})
    await module.get("mixpanel", "/app/me")
    call = _sent(provider, "/api/app/me")
    assert call.url.host == "eu.mixpanel.com" and _basic(call) == "svc.user:sa-secret"


async def test_clio_reads_who_am_i(env, provider, user_context, monkeypatch):
    module = _module(env, monkeypatch, "clio")
    provider.answers["/oauth/token"] = (200, {**TOKEN, "expires_in": 2592000})
    provider.answers["/api/v4/users/who_am_i"] = (200, {"data": {"id": 123456789, "name": "Demo User"}})
    opened, result = await _connect(module, "clio")
    assert result["status"] == "connected", json.dumps(result, default=str)
    assert "scope=" not in opened["authorize_url"]
    assert _form(_sent(provider, "/oauth/token"))["client_secret"] == "clio-secret"
    assert _row(module)["account_label"] == "Demo User"


def test_pagerduty_accepts_any_listed_v1_signature():
    profile = json.loads((PROFILES / "pagerduty" / "profile.json").read_text(encoding="utf-8"))
    scheme = scheme_from_config(profile["webhooks"]["signature"])
    body = b'{"event": {"event_type": "incident.triggered"}}'
    good = hmac.new(b"new-secret", body, hashlib.sha256).hexdigest()
    header = {"X-PagerDuty-Signature": f"v1={'0' * 64},v1={good}"}
    url = "https://kirak.example/integrations/pagerduty/webhooks"
    verify_signature(scheme, secret="new-secret", headers=header, body=body, method="POST", url=url)
    with pytest.raises(WebhookRejected):
        verify_signature(scheme, secret="new-secret", headers={"X-PagerDuty-Signature": f"v1={'0' * 64}"},
                         body=body, method="POST", url=url)

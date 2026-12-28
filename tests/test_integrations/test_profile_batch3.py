# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Eight more community profiles from the profile repo, each chosen for a pattern the first 31 do not use: a data
center picked per instance and a non-Bearer token scheme (Zoho), the API host and account from a userinfo lookup
(Docusign), PKCE with HTTP Basic (X, Spotify), a required User-Agent (Reddit), a Client-Id header on every call
(Twitch), a token with no scopes and no expiry (ClickUp), the account in the token response (Strava).

Same harness as test_profile_batch2.py: the profiles are read from the repo checkout and run through the module
against a fake provider answering with the vendor's documented shapes. xfail tests name an LT item."""
import json
import os
from pathlib import Path

import pytest

from kirak.integrations import store
from tests.test_integrations.test_connect_flow import (  # noqa: F401  (fixtures)
    env, finish, make_module, open_link, provider, query, start, user_context,
)
from tests.test_integrations.test_profile_batch2 import (
    TOKEN, _basic, _connect, _form, _module, _project, _refresh, _row, _sent,
)

CORE = Path(__file__).resolve().parents[2]
PROFILES = Path(os.environ.get("KIRAK_PROFILES_PATH") or CORE.parent / "kirak-integration-profiles") / "profiles"
BATCH = ["zoho-crm", "docusign", "x", "reddit", "twitch", "clickup", "strava", "spotify"]

pytestmark = pytest.mark.skipif(not all((PROFILES / n / "profile.json").is_file() for n in BATCH),
                                reason=f"the profile repo is not checked out at {PROFILES.parent}")

DS_ACCOUNT = "0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"


def _pkce_sent(provider, path):
    form = _form(_sent(provider, path))
    return "code_verifier" in form


class TestZoho:
    USER = {"users": [{"id": "4150868000000225013", "email": "ana@example.com"}]}

    async def _connect(self, module, provider, api_domain="https://www.zohoapis.com",
                       server="https://accounts.zoho.com"):
        """Zoho's callback names the user's data center: accounts-server (and location)."""
        provider.answers["/oauth/v2/token"] = (200, {**TOKEN, "api_domain": api_domain})
        provider.answers["/crm/v8/users"] = (200, self.USER)
        opened = await open_link(module, await start(module, name="zoho-crm"), name="zoho-crm")
        result = await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"],
                              name="zoho-crm", callback={"accounts-server": server, "location": "x"})
        return opened, result

    async def test_the_zoho_token_scheme_and_the_api_domain(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "zoho-crm")
        opened, result = await self._connect(module, provider)
        assert result["status"] == "connected", result
        url = opened["authorize_url"]
        assert url.startswith("https://accounts.zoho.com/oauth/v2/auth?")
        assert query(url, "access_type") == "offline" and query(url, "prompt") == "consent"
        assert query(url, "scope") == "ZohoCRM.users.READ,ZohoCRM.modules.ALL"
        lookup = _sent(provider, "/crm/v8/users")
        assert lookup.headers["authorization"] == "Zoho-oauthtoken at-1"
        assert _row(module)["account_label"] == "ana@example.com"
        provider.answers["/crm/v8/Leads"] = (200, {"data": []})
        await module.get("zoho-crm", "/Leads")
        assert _sent(provider, "/crm/v8/Leads").headers["authorization"] == "Zoho-oauthtoken at-1"

    async def test_one_instance_serves_every_data_center(self, env, provider, user_context, monkeypatch):
        """The code is exchanged at the data center the callback names, and the refresh goes there too."""
        module = _module(env, monkeypatch, "zoho-crm")
        opened, result = await self._connect(module, provider, api_domain="https://www.zohoapis.eu",
                                             server="https://accounts.zoho.eu")
        assert opened["authorize_url"].startswith("https://accounts.zoho.com/oauth/v2/auth?")
        assert result["status"] == "connected", result
        assert _sent(provider, "/oauth/v2/token").url.host == "accounts.zoho.eu"
        assert _sent(provider, "/crm/v8/users").url.host == "www.zohoapis.eu"
        row = _row(module)
        assert row["connection_values"] == {"accounts_server": "https://accounts.zoho.eu",
                                            "api_domain": "https://www.zohoapis.eu"}
        from datetime import timedelta

        from kirak.integrations.tokens import utc_now
        row["refreshed_at"] = utc_now().replace(year=2000)
        row["expires_at"] = utc_now() - timedelta(seconds=10)
        provider.calls.clear()
        provider.answers["/oauth/v2/token"] = (200, {**TOKEN, "access_token": "at-2"})
        provider.answers["/crm/v8/Leads"] = (200, {"data": []})
        await module.get("zoho-crm", "/Leads")
        refresh = _sent(provider, "/oauth/v2/token")
        assert refresh.url.host == "accounts.zoho.eu" and _form(refresh)["grant_type"] == "refresh_token"
        assert _sent(provider, "/crm/v8/Leads").headers["authorization"] == "Zoho-oauthtoken at-2"

    async def test_a_forged_data_center_is_refused_before_the_exchange(self, env, provider, user_context,
                                                                       monkeypatch):
        """The callback's query can be forged, and the client secret goes to the token host."""
        module = _module(env, monkeypatch, "zoho-crm")
        _, result = await self._connect(module, provider, server="https://accounts.zoho.eu.evil.example")
        assert result["status"] != "connected"
        assert not [r for r in provider.calls if r.url.path == "/oauth/v2/token"]

    async def test_the_credentials_check_waits_for_a_user(self, env, provider, monkeypatch):
        module = _module(env, monkeypatch, "zoho-crm")
        result = await module.instance("zoho-crm").check()
        assert result.status == "unverified"


class TestDocusign:
    USERINFO = {"sub": "u-1", "email": "ana@example.com", "accounts": [
        {"account_id": DS_ACCOUNT, "is_default": True, "account_name": "Acme", "base_uri": "https://demo.docusign.net"}]}

    async def test_the_api_host_and_account_come_from_userinfo(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "docusign")
        provider.answers["/oauth/token"] = (200, {**TOKEN, "expires_in": 28800})
        provider.answers["/oauth/userinfo"] = (200, self.USERINFO)
        opened, result = await _connect(module, "docusign")
        assert opened["authorize_url"].startswith("https://account-d.docusign.com/oauth/auth?")
        assert result["status"] == "connected", result
        assert _basic(_sent(provider, "/oauth/token")) == "docusign-client:docusign-secret"
        row = _row(module)
        assert row["account_id"] == DS_ACCOUNT and row["account_label"] == "Acme"
        assert row["connection_values"] == {"base_uri": "https://demo.docusign.net", "account_id": DS_ACCOUNT}
        provider.answers[f"/restapi/v2.1/accounts/{DS_ACCOUNT}/settings"] = (200, {"accountSettings": []})
        check = await module.check_connection({"integration": "docusign", "connection_id": row["id"]})
        assert check["data"]["verified"] is True
        assert _sent(provider, f"/restapi/v2.1/accounts/{DS_ACCOUNT}/settings").url.host == "demo.docusign.net"

    async def test_the_default_account_is_taken_not_the_first(self, env, provider, user_context, monkeypatch):
        """accounts[is_default=true] picks the default account, wherever it is in the list."""
        module = _module(env, monkeypatch, "docusign")
        provider.answers["/oauth/token"] = (200, TOKEN)
        other = "11111111-2222-3333-4444-555555555555"
        provider.answers["/oauth/userinfo"] = (200, {**self.USERINFO, "accounts": [
            {"account_id": other, "is_default": False, "account_name": "Old", "base_uri": "https://na2.docusign.net"},
            self.USERINFO["accounts"][0]]})
        _, result = await _connect(module, "docusign")
        assert result["status"] == "connected", result
        row = _row(module)
        assert row["account_id"] == DS_ACCOUNT and row["account_label"] == "Acme"
        assert row["connection_values"] == {"base_uri": "https://demo.docusign.net", "account_id": DS_ACCOUNT}

    async def test_no_default_account_fails_the_connect(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "docusign")
        provider.answers["/oauth/token"] = (200, TOKEN)
        provider.answers["/oauth/userinfo"] = (200, {**self.USERINFO, "accounts": [
            {**self.USERINFO["accounts"][0], "is_default": False}]})
        _, result = await _connect(module, "docusign")
        assert result["status"] != "connected" and module._kirak.rows("integration_connections") == []

    async def test_a_base_uri_off_docusign_is_refused(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "docusign")
        provider.answers["/oauth/token"] = (200, TOKEN)
        bad = {**self.USERINFO, "accounts": [{**self.USERINFO["accounts"][0], "base_uri": "https://evil.example"}]}
        provider.answers["/oauth/userinfo"] = (200, bad)
        _, result = await _connect(module, "docusign")
        assert result["status"] != "connected" and module._kirak.rows("integration_connections") == []


class TestX:
    async def test_pkce_with_basic_and_rotating_refresh(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "x")
        provider.answers["/2/oauth2/token"] = (200, {**TOKEN, "expires_in": 7200,
                                                     "scope": "tweet.read users.read offline.access"})
        provider.answers["/2/users/me"] = (200, {"data": {"id": "2244994945", "username": "ana"}})
        opened, result = await _connect(module, "x")
        assert result["status"] == "connected", result
        assert "offline.access" in query(opened["authorize_url"], "scope").split(" ")
        assert query(opened["authorize_url"], "code_challenge_method") == "S256"
        assert _basic(_sent(provider, "/2/oauth2/token")) == "x-client:x-secret"
        assert _pkce_sent(provider, "/2/oauth2/token")
        assert _row(module)["account_label"] == "ana"
        await _refresh(module, provider, "x", "/2/oauth2/token",
                       {**TOKEN, "access_token": "at-2", "refresh_token": "rt-2"}, "/users/me", rotated=True)


class TestReddit:
    UA = "Acme-CRM/1.4.0 (+https://app.acme.example) Kirak/0.0.0"

    async def test_the_apps_user_agent_on_every_request(self, env, provider, user_context, monkeypatch):
        """Reddit wants a unique User-Agent on every request, the token request included. Kirak sends the
        app's own (built from kirak.json) on every outbound call, so the profile needs none."""
        from kirak.core import http
        monkeypatch.setattr(http, "_user_agent", self.UA)
        module = _module(env, monkeypatch, "reddit")
        provider.answers["/api/v1/access_token"] = (200, {**TOKEN, "expires_in": 86400, "scope": "identity read"})
        provider.answers["/api/v1/me"] = (200, {"id": "t2abc", "name": "ana"})
        opened, result = await _connect(module, "reddit")
        assert result["status"] == "connected", result
        assert query(opened["authorize_url"], "duration") == "permanent"
        token = _sent(provider, "/api/v1/access_token")
        assert _basic(token) == "reddit-client:reddit-secret" and token.headers["user-agent"] == self.UA
        assert _sent(provider, "/api/v1/me").headers["user-agent"] == self.UA
        provider.answers["/subreddits/mine/subscriber"] = (200, {"data": {"children": [], "after": None}})
        await module.get("reddit", "/subreddits/mine/subscriber")
        assert _sent(provider, "/subreddits/mine/subscriber").headers["user-agent"] == self.UA


class TestTwitch:
    CLIENT = "abcdefghijklmnopqrstuvwxyz0123"

    async def test_client_id_on_every_api_call(self, env, provider, user_context, monkeypatch):
        """The profile's Client-Id header is the instance's own client_id ({client_id})."""
        module = _module(env, monkeypatch, "twitch", {"client_id": self.CLIENT})
        provider.answers["/oauth2/token"] = (200, {**TOKEN, "expires_in": 14000, "scope": ["user:read:email"]})
        provider.answers["/helix/users"] = (200, {"data": [{"id": "141981764", "login": "ana"}]})
        _, result = await _connect(module, "twitch")
        assert result["status"] == "connected", result
        assert _form(_sent(provider, "/oauth2/token"))["client_secret"] == "twitch-secret"
        lookup = _sent(provider, "/helix/users")
        assert lookup.headers["client-id"] == self.CLIENT and lookup.headers["authorization"] == "Bearer at-1"
        assert _row(module)["account_label"] == "ana"
        provider.calls.clear()
        await module.get("twitch", "/users")
        assert _sent(provider, "/helix/users").headers["client-id"] == self.CLIENT


class TestClickUp:
    async def test_no_scopes_and_no_expiry(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "clickup")
        provider.answers["/api/v2/oauth/token"] = (200, {"access_token": "cu-1", "type": "Bearer"})
        provider.answers["/api/v2/user"] = (200, {"user": {"id": 123, "email": "ana@example.com"}})
        opened, result = await _connect(module, "clickup")
        assert result["status"] == "connected", result
        assert "scope=" not in opened["authorize_url"]
        row = _row(module)
        assert row["expires_at"] is None and row["account_id"] == "123"
        provider.answers["/api/v2/team"] = (200, {"teams": []})
        await module.get("clickup", "/team")
        assert _sent(provider, "/api/v2/team").headers["authorization"] == "Bearer cu-1"


class TestStrava:
    ATHLETE = {"id": 134815, "username": "ana", "firstname": "Ana"}

    async def test_the_athlete_from_the_token_and_comma_scopes(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "strava")
        provider.answers["/oauth/token"] = (200, {**TOKEN, "expires_in": 21600, "athlete": self.ATHLETE})
        opened, result = await _connect(module, "strava")
        assert result["status"] == "connected", result
        assert query(opened["authorize_url"], "scope") == "read,activity:read"
        assert query(opened["authorize_url"], "approval_prompt") == "auto"
        row = _row(module)
        assert row["account_id"] == "134815" and row["account_label"] == "ana"
        provider.answers["/api/v3/athlete/activities"] = (200, [])
        await _refresh(module, provider, "strava", "/oauth/token",
                       {**TOKEN, "access_token": "at-2", "refresh_token": "rt-2"}, "/athlete/activities",
                       rotated=True)


class TestSpotify:
    async def test_pkce_basic_and_a_refresh_without_a_new_refresh_token(self, env, provider, user_context,
                                                                         monkeypatch):
        module = _module(env, monkeypatch, "spotify")
        provider.answers["/api/token"] = (200, {**TOKEN, "scope": "user-read-email user-read-private"})
        provider.answers["/v1/me"] = (200, {"id": "ana123", "email": "ana@example.com"})
        opened, result = await _connect(module, "spotify")
        assert result["status"] == "connected", result
        assert query(opened["authorize_url"], "code_challenge_method") == "S256"
        assert _basic(_sent(provider, "/api/token")) == "spotify-client:spotify-secret"
        assert _row(module)["account_id"] == "ana123"
        provider.answers["/v1/me/playlists"] = (200, {"items": [], "next": None})
        await _refresh(module, provider, "spotify", "/api/token",
                       {"access_token": "at-2", "token_type": "Bearer", "expires_in": 3600},
                       "/me/playlists", rotated=False)
        assert store.read_credentials(_row(module))["refresh_token"] == "rt-1"

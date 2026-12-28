# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Five more community profiles, chosen for patterns the first 39 do not use: an app-level token only (Auth0
Management API, client credentials), Standard Webhooks through Svix and IETF rate-limit headers (Resend), several
accounts per user with a header that follows the active one (Harvest), a GraphQL-only API whose tokens never expire
(monday.com), and per-route rate-limit buckets with Ed25519-signed webhooks (Discord).

Same harness as test_profile_batch2.py: the profiles are read from the repo checkout and run through the module
against a fake provider answering with the vendor's documented shapes. xfail tests name an LT item."""
import base64
import hashlib
import hmac
import json
import os
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from kirak.core.exceptions import KirakException
from kirak.integrations import quota
from tests.test_integrations.test_connect_flow import (  # noqa: F401  (fixtures)
    env, finish, make_module, open_link, provider, query, start, user_context,
)
from tests.test_integrations.test_profile_batch2 import _connect, _form, _module, _project, _row, _sent

CORE = Path(__file__).resolve().parents[2]
PROFILES = Path(os.environ.get("KIRAK_PROFILES_PATH") or CORE.parent / "kirak-integration-profiles") / "profiles"
BATCH = ["auth0-management", "resend", "harvest", "monday", "discord"]

pytestmark = pytest.mark.skipif(not all((PROFILES / n / "profile.json").is_file() for n in BATCH),
                                reason=f"the profile repo is not checked out at {PROFILES.parent}")


class TestAuth0Management:
    DOMAIN = "acme.us.auth0.com"
    APP_TOKEN = {"access_token": "m2m-1", "token_type": "Bearer", "expires_in": 86400}

    def _module(self, env, monkeypatch, domain=DOMAIN):
        monkeypatch.setenv("KIRAK_INTEGRATION_AUTH0_CLIENT_SECRET", "auth0-secret")
        cfg = {"type": "oauth2", "profile": "auth0-management", "client_id": "m2m-client", "grant": "client_credentials",
               "settings": {"domain": domain}}
        return make_module(env, {"auth0": cfg}, path=_project(env, "auth0-management"))

    async def test_the_app_token_comes_from_the_client_credentials(self, env, provider, monkeypatch):
        module = self._module(env, monkeypatch)
        provider.answers["/oauth/token"] = (200, self.APP_TOKEN)
        provider.answers["/api/v2/users"] = (200, [], {"x-ratelimit-remaining": "49", "x-ratelimit-limit": "50",
                                                       "x-ratelimit-reset": str(int(time.time()) + 60)})
        await module.get("auth0", "/users")
        grant = _sent(provider, "/oauth/token")
        assert grant.url.host == self.DOMAIN and _form(grant)["grant_type"] == "client_credentials"
        assert _form(grant)["client_id"] == "m2m-client" and _form(grant)["client_secret"] == "auth0-secret"
        call = _sent(provider, "/api/v2/users")
        assert call.url.host == self.DOMAIN and call.headers["authorization"] == "Bearer m2m-1"
        known = quota.quota_of(module.instance("auth0"), None)
        assert (known.remaining, known.limit) == (49, 50)

    async def test_users_cannot_connect(self, env, provider, user_context, monkeypatch):
        module = self._module(env, monkeypatch)
        with pytest.raises(KirakException) as refused:
            await start(module, name="auth0")
        assert refused.value.code == "INTEGRATION_APP_GRANT"

    def test_a_domain_off_auth0_is_refused(self, env, monkeypatch, tmp_path):
        from kirak.validation.integrations import SETTING_INVALID, check_integrations
        _project(tmp_path, "auth0-management")
        manifest = {"integrations": {"providers": {"auth0": {
            "profile": "auth0-management", "client_id": "c", "grant": "client_credentials",
            "settings": {"domain": "auth0.com.evil.example"}}}}}
        assert SETTING_INVALID in [p.code for p in check_integrations(tmp_path, manifest, ["integrations"])]

    async def test_the_grant_sends_the_management_api_audience(self, env, provider, monkeypatch):
        module = self._module(env, monkeypatch)
        provider.answers["/oauth/token"] = (200, self.APP_TOKEN)
        provider.answers["/api/v2/users"] = (200, [])
        await module.get("auth0", "/users")
        assert _form(_sent(provider, "/oauth/token")).get("audience") == f"https://{self.DOMAIN}/api/v2/"

    async def test_paging_starts_at_page_zero(self, env, provider, monkeypatch):
        module = self._module(env, monkeypatch)
        provider.answers["/oauth/token"] = (200, self.APP_TOKEN)

        def users(request):
            page = request.url.params.get("page")
            return (200, [{"user_id": f"u{page}"}] if page in ("0", "1") else [])
        provider.answers["/api/v2/users"] = (200, users)
        ids = [user["user_id"] async for user in module.paginate("auth0", "/users")]
        assert ids == ["u0", "u1"]


def _svix_secret():
    return "whsec_" + base64.b64encode(b"resend-test-key-32-bytes-long!!!").decode()


def _svix_headers(body, msg_id="msg_1", secret=None, ts=None):
    ts = str(ts or int(time.time()))
    key = base64.b64decode((secret or _svix_secret())[len("whsec_"):])
    sig = base64.b64encode(hmac.new(key, f"{msg_id}.{ts}.{body}".encode(), hashlib.sha256).digest()).decode()
    return {"svix-id": msg_id, "svix-timestamp": ts, "svix-signature": f"v1,{sig}"}


class TestResend:
    def _module(self, env, monkeypatch, webhook=True):
        monkeypatch.setenv("KIRAK_INTEGRATION_RESEND_API_KEY", "re_live_key")
        if webhook:
            monkeypatch.setenv("KIRAK_INTEGRATION_RESEND_WEBHOOK_SECRET", _svix_secret())
        return _module(env, monkeypatch, "resend", {"key_owner": "app"}, profile_type="api_key")

    async def test_calls_carry_the_key_and_read_the_rate_limit(self, env, provider, monkeypatch):
        module = self._module(env, monkeypatch)
        provider.answers["/domains"] = (200, {"data": []}, {"ratelimit-limit": "10", "ratelimit-remaining": "9",
                                                            "ratelimit-reset": "1"})
        await module.get("resend", "/domains")
        assert _sent(provider, "/domains").headers["authorization"] == "Bearer re_live_key"
        known = quota.quota_of(module.instance("resend"), None)
        assert (known.remaining, known.limit) == (9, 10) and known.reset_at <= time.time() + 2

    async def test_a_svix_signed_webhook_is_accepted_named_and_deduplicated(self, env, provider, user_context,
                                                                           monkeypatch):
        module = self._module(env, monkeypatch)
        body = json.dumps({"type": "email.delivered", "data": {"email_id": "e1"}})
        delivery = {"integration": "resend", "body": body, "method": "POST",
                    "url": "https://kirak.example/integrations/resend/webhooks", "headers": _svix_headers(body)}
        first = await module.handle_webhook(delivery)
        assert first["data"]["event"] == "email.delivered" and first["data"]["duplicate"] is False
        assert (await module.handle_webhook(delivery))["data"]["duplicate"] is True

    async def test_a_forged_or_late_webhook_is_refused(self, env, provider, user_context, monkeypatch):
        from kirak.core.webhooks import WebhookRejected
        module = self._module(env, monkeypatch)
        body = json.dumps({"type": "email.bounced"})
        forged = _svix_headers(body, secret="whsec_" + base64.b64encode(b"x" * 32).decode())
        late = _svix_headers(body, ts=int(time.time()) - 3600)
        for headers in (forged, late):
            with pytest.raises(WebhookRejected):
                await module.handle_webhook({"integration": "resend", "body": body, "method": "POST",
                                             "url": "https://kirak.example/w", "headers": headers})

    async def test_lists_page_with_the_last_items_id(self, env, provider, monkeypatch):
        module = self._module(env, monkeypatch, webhook=False)

        def emails(request):
            if request.url.params.get("after") == "e2":
                return (200, {"data": [{"id": "e3"}], "has_more": False})
            return (200, {"data": [{"id": "e1"}, {"id": "e2"}], "has_more": True})
        provider.answers["/emails"] = (200, emails)
        ids = [email["id"] async for email in module.paginate("resend", "/emails")]
        assert ids == ["e1", "e2", "e3"]


class TestHarvest:
    ACCOUNTS = {"user": {"id": 7, "first_name": "Ana", "last_name": "Diaz", "email": "ana@example.com"},
                "accounts": [{"id": 1001, "name": "Acme", "product": "harvest"},
                             {"id": 2002, "name": "Acme Forecast", "product": "forecast"},
                             {"id": 3003, "name": "Side Project", "product": "harvest"}]}

    async def _connected(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "harvest")
        provider.answers["/api/v2/oauth2/token"] = (200, {"access_token": "hv-1", "token_type": "bearer",
                                                          "expires_in": 1209600, "refresh_token": "hv-r"})
        provider.answers["/api/v2/accounts"] = (200, self.ACCOUNTS)
        opened, result = await _connect(module, "harvest")
        assert result["status"] == "connected", result
        return module, opened

    async def test_every_account_is_a_site_and_calls_carry_the_active_one(self, env, provider, user_context,
                                                                          monkeypatch):
        module, opened = await self._connected(env, provider, user_context, monkeypatch)
        assert query(opened["authorize_url"], "scope") == "harvest:all"
        row = _row(module)
        assert (row["account_id"], row["account_label"]) == ("7", "ana@example.com")
        assert row["site_id"] == "1001" and [s["id"] for s in row["sites"]] == ["1001", "3003"]
        provider.answers["/v2/users/me"] = (200, {"id": 7})
        await module.get("harvest", "/users/me")
        call = _sent(provider, "/v2/users/me")
        assert call.url.host == "api.harvestapp.com" and call.headers["harvest-account-id"] == "1001"
        await module.set_site({"integration": "harvest", "connection_id": row["id"], "site": "3003"})
        provider.calls.clear()
        await module.get("harvest", "/users/me")
        assert _sent(provider, "/v2/users/me").headers["harvest-account-id"] == "3003"

    async def test_lists_page_by_their_next_link(self, env, provider, user_context, monkeypatch):
        module, _ = await self._connected(env, provider, user_context, monkeypatch)

        def entries(request):
            if request.url.params.get("page") == "2":
                return (200, {"time_entries": [{"id": 3}], "links": {"next": None}})
            return (200, {"time_entries": [{"id": 1}, {"id": 2}],
                          "links": {"next": "https://api.harvestapp.com/v2/time_entries?page=2"}})
        provider.answers["/v2/time_entries"] = (200, entries)
        ids = [e["id"] async for e in module.paginate("harvest", "/time_entries", items_path="time_entries")]
        assert ids == [1, 2, 3]

    async def test_forecast_accounts_are_not_sites(self, env, provider, user_context, monkeypatch):
        module, _ = await self._connected(env, provider, user_context, monkeypatch)
        assert [s["id"] for s in _row(module)["sites"]] == ["1001", "3003"]


class TestMonday:
    async def test_the_graphql_lookup_and_check(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "monday")
        provider.answers["/oauth2/token"] = (200, {"access_token": "mo-1", "token_type": "Bearer",
                                                   "scope": "me:read boards:read"})

        def graphql(request):
            sent = json.loads(request.content)
            assert request.method == "POST" and "me" in sent["query"]
            return (200, {"data": {"me": {"id": 42, "email": "ana@example.com"}}})
        provider.answers["/v2"] = (200, graphql)
        opened, result = await _connect(module, "monday")
        assert result["status"] == "connected", result
        assert query(opened["authorize_url"], "scope") == "me:read boards:read"
        assert _form(_sent(provider, "/oauth2/token"))["client_secret"] == "monday-secret"
        row = _row(module)
        assert (row["account_id"], row["account_label"]) == ("42", "ana@example.com") and row["expires_at"] is None
        check = await module.check_connection({"integration": "monday", "connection_id": row["id"]})
        assert check["data"]["verified"] is True

    async def test_a_429_on_a_query_is_not_retried(self, env, provider, user_context, monkeypatch):
        """A GraphQL query is a POST, which Kirak does not retry; the app sees the 429 and its Retry-After."""
        module = _module(env, monkeypatch, "monday")
        provider.answers["/oauth2/token"] = (200, {"access_token": "mo-1", "token_type": "Bearer"})
        provider.answers["/v2"] = (200, {"data": {"me": {"id": 42, "email": "a@example.com"}}})
        await _connect(module, "monday")
        provider.answers["/v2"] = (429, {"error_code": "COMPLEXITY_BUDGET_EXHAUSTED"}, {"Retry-After": "1"})
        provider.calls.clear()
        response = await module.post("monday", "/v2", json={"query": "{ boards { id } }"})
        assert response.status_code == 429 and len(provider.calls) == 1

    async def test_the_complexity_budget_is_known(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "monday")
        provider.answers["/oauth2/token"] = (200, {"access_token": "mo-1", "token_type": "Bearer"})
        provider.answers["/v2"] = (200, {"data": {"me": {"id": 42, "email": "a@example.com"},
                                                  "complexity": {"after": 9_990_000, "reset_in_x_seconds": 30}}})
        await _connect(module, "monday")
        async with module.client("monday") as api:
            await api.post("/v2", json={"query": "{ complexity { after } me { id } }"})
            assert api.quota["remaining"] == 9_990_000

    async def test_a_spent_complexity_budget_holds_the_next_call(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "monday")
        provider.answers["/oauth2/token"] = (200, {"access_token": "mo-1", "token_type": "Bearer"})
        provider.answers["/v2"] = (200, {"data": {"me": {"id": 42, "email": "a@example.com"},
                                                  "complexity": {"after": 0, "reset_in_x_seconds": 30}}})
        await _connect(module, "monday")
        await module.post("monday", "/v2", json={"query": "{ complexity { after } me { id } }"})
        provider.calls.clear()
        with pytest.raises(KirakException) as ei:
            await module.post("monday", "/v2", json={"query": "{ me { id } }"})
        assert ei.value.code == "INTEGRATION_RATE_LIMITED" and provider.calls == []


class TestDiscord:
    BOT_TOKEN = "discord-bot-token-0001"

    async def _connected(self, env, provider, user_context, monkeypatch, extra=None):
        module = _module(env, monkeypatch, "discord", {"key_owner": "user", **(extra or {})}, profile_type="api_key")
        provider.answers["/api/v10/users/@me"] = (200, {"id": "80351110224678912", "username": "nelly", "bot": True})
        result = await module.save_key({"integration": "discord", "api_key": self.BOT_TOKEN})
        assert result["data"]["status"] == "saved", result
        return module

    async def test_connect_disconnect_and_rate_limits(self, env, provider, user_context, monkeypatch):
        module = await self._connected(env, provider, user_context, monkeypatch)
        assert _sent(provider, "/api/v10/users/@me").headers["authorization"] == f"Bot {self.BOT_TOKEN}"
        row = _row(module)
        assert row["account_label"] == "...0001"
        reset = f"{time.time() + 30:.3f}"
        provider.answers["/api/v10/users/@me"] = (200, {"id": "8"}, {"X-RateLimit-Remaining": "4",
                                                                     "X-RateLimit-Limit": "5",
                                                                     "X-RateLimit-Reset": reset})
        provider.calls.clear()
        await module.get("discord", "/users/@me")
        assert _sent(provider, "/api/v10/users/@me").headers["authorization"] == f"Bot {self.BOT_TOKEN}"
        known = quota.quota_of(module.instance("discord"), row["id"])
        assert (known.remaining, known.limit) == (4, 5)
        await module.disconnect({"integration": "discord", "connection_id": row["id"]})
        with pytest.raises(KirakException):
            await module.get("discord", "/users/@me")

    async def test_a_token_discord_refuses_is_not_saved(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "discord", {"key_owner": "user"}, profile_type="api_key")
        provider.answers["/api/v10/users/@me"] = (401, {"message": "401: Unauthorized", "code": 0})
        with pytest.raises(KirakException) as refused:
            await module.save_key({"integration": "discord", "api_key": self.BOT_TOKEN})
        assert refused.value.code == "INTEGRATION_KEY_INVALID"
        assert module._kirak.rows("integration_connections") == []

    async def test_a_spent_bucket_does_not_hold_other_routes(self, env, provider, user_context, monkeypatch):
        module = await self._connected(env, provider, user_context, monkeypatch)
        provider.answers["/api/v10/users/@me"] = (200, {}, {
            "X-RateLimit-Remaining": "0", "X-RateLimit-Limit": "5", "X-RateLimit-Bucket": "abc",
            "X-RateLimit-Reset": f"{time.time() + 600:.3f}"})
        await module.get("discord", "/users/@me")
        provider.answers["/api/v10/users/@me/guilds"] = (200, [])
        response = await module.get("discord", "/users/@me/guilds")
        assert response.status_code == 200

    async def test_lists_page_by_the_last_items_id_until_a_page_is_empty(self, env, provider, user_context,
                                                                         monkeypatch):
        module = await self._connected(env, provider, user_context, monkeypatch)
        pages = {None: [{"id": "g1"}, {"id": "g2"}], "g2": [{"id": "g3"}], "g3": []}

        def guilds(request):
            return (200, pages[request.url.params.get("after")])
        provider.answers["/api/v10/users/@me/guilds"] = (200, guilds)
        ids = [guild["id"] async for guild in module.paginate("discord", "/users/@me/guilds")]
        assert ids == ["g1", "g2", "g3"]

    async def test_an_interaction_ping_is_answered(self, env, provider, user_context, monkeypatch):
        key = Ed25519PrivateKey.generate()
        public_key = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
        module = await self._connected(env, provider, user_context, monkeypatch,
                                       {"settings": {"public_key": public_key}})
        body = json.dumps({"type": 1})
        timestamp = str(int(time.time()))
        signature = key.sign((timestamp + body).encode("utf-8")).hex()
        result = await module.handle_webhook(_ping(body, signature, timestamp))
        assert result["data"]["handshake"] == {"type": 1}

    async def test_a_ping_signed_by_another_key_is_refused(self, env, provider, user_context, monkeypatch):
        from kirak.core.webhooks import WebhookRejected
        key = Ed25519PrivateKey.generate()
        public_key = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
        module = await self._connected(env, provider, user_context, monkeypatch,
                                       {"settings": {"public_key": public_key}})
        body = json.dumps({"type": 1})
        timestamp = str(int(time.time()))
        forged = Ed25519PrivateKey.generate().sign((timestamp + body).encode("utf-8")).hex()
        with pytest.raises(WebhookRejected):
            await module.handle_webhook(_ping(body, forged, timestamp))


def _ping(body, signature, timestamp):
    return {"integration": "discord", "body": body, "method": "POST", "url": "https://kirak.example/w",
            "headers": {"X-Signature-Ed25519": signature, "X-Signature-Timestamp": timestamp}}

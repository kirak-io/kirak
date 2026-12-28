# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Six more community profiles, chosen for patterns the first 48 do not use: an API key as the HTTP Basic password
and form-encoded webhooks signed over sorted fields (Twilio), an API key as the Basic user name with a fixed
password (Freshdesk), webhooks signed over the public URL and an expiry given as a time (Square), a webhook
signature inside the JSON body (Mailgun), workspaces as sites with rotating refresh tokens (Bitbucket), and a
client that signs a JWT instead of sending a secret (Okta).

Same harness as test_profile_batch2.py: the profiles are read from the repo checkout and run through the module
against a fake provider answering with the vendor's documented shapes. xfail tests name an LT item."""
import base64
import hashlib
import hmac
import json
import os
import time
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from kirak.integrations import quota, store
from tests.test_integrations.test_connect_flow import (  # noqa: F401  (fixtures)
    env, finish, make_module, open_link, provider, query, start, user_context,
)
from tests.test_integrations.test_profile_batch2 import _basic, _connect, _form, _module, _project, _row, _sent

CORE = Path(__file__).resolve().parents[2]
PROFILES = Path(os.environ.get("KIRAK_PROFILES_PATH") or CORE.parent / "kirak-integration-profiles") / "profiles"
BATCH = ["twilio", "freshdesk", "square", "mailgun", "bitbucket", "okta"]

pytestmark = pytest.mark.skipif(not all((PROFILES / n / "profile.json").is_file() for n in BATCH),
                                reason=f"the profile repo is not checked out at {PROFILES.parent}")

SID = "AC" + "0123456789abcdef" * 2


def _key_module(env, monkeypatch, name, settings=None, webhook_secret=None):
    monkeypatch.setenv(f"KIRAK_INTEGRATION_{name.upper()}_API_KEY", f"{name}-key")
    if webhook_secret:
        monkeypatch.setenv(f"KIRAK_INTEGRATION_{name.upper()}_WEBHOOK_SECRET", webhook_secret)
    extra = {"key_owner": "app", **({"settings": settings} if settings else {})}
    return _module(env, monkeypatch, name, extra, profile_type="api_key")


class TestTwilio:
    async def test_calls_send_the_sid_and_the_auth_token(self, env, provider, monkeypatch):
        module = _key_module(env, monkeypatch, "twilio", {"account_sid": SID})
        provider.answers[f"/2010-04-01/Accounts/{SID}/Messages.json"] = (200, {"messages": []})
        await module.get("twilio", "/Messages.json")
        assert _basic(_sent(provider, f"/2010-04-01/Accounts/{SID}/Messages.json")) == f"{SID}:twilio-key"

    async def test_a_status_callback_is_accepted(self, env, provider, user_context, monkeypatch):
        module = _key_module(env, monkeypatch, "twilio", {"account_sid": SID}, webhook_secret="auth-token")
        url = "https://kirak.example/integrations/twilio/webhooks"
        fields = {"MessageSid": "SM1", "MessageStatus": "delivered", "AccountSid": SID}
        signed = url + "".join(k + fields[k] for k in sorted(fields))
        signature = base64.b64encode(hmac.new(b"auth-token", signed.encode(), hashlib.sha1).digest()).decode()
        body = "&".join(f"{k}={v}" for k, v in fields.items())
        result = await module.handle_webhook({"integration": "twilio", "body": body, "method": "POST", "url": url,
                                              "headers": {"X-Twilio-Signature": signature,
                                                          "Content-Type": "application/x-www-form-urlencoded"}})
        assert result["data"]["duplicate"] is False

    def test_a_malformed_sid_is_refused(self, tmp_path):
        from kirak.validation.integrations import SETTING_INVALID, check_integrations
        _project(tmp_path, "twilio")
        manifest = {"integrations": {"providers": {"twilio": {
            "type": "api_key", "profile": "twilio", "key_owner": "app", "settings": {"account_sid": "AC1"}}}}}
        assert SETTING_INVALID in [p.code for p in check_integrations(tmp_path, manifest, ["integrations"])]


class TestFreshdesk:
    async def test_the_key_is_the_basic_user_and_lists_page_by_link(self, env, provider, monkeypatch):
        module = _key_module(env, monkeypatch, "freshdesk", {"domain": "acme"})

        def tickets(request):
            if request.url.params.get("page") == "2":
                return (200, [{"id": 3}], {"X-RateLimit-Remaining": "48", "X-RateLimit-Total": "50"})
            return (200, [{"id": 1}, {"id": 2}], {
                "Link": '<https://acme.freshdesk.com/api/v2/tickets?page=2&per_page=100>; rel="next"',
                "X-RateLimit-Remaining": "49", "X-RateLimit-Total": "50"})
        provider.answers["/api/v2/tickets"] = (200, tickets)
        ids = [t["id"] async for t in module.paginate("freshdesk", "/tickets")]
        assert ids == [1, 2, 3]
        first = provider.calls[0]
        assert first.url.host == "acme.freshdesk.com" and _basic(first) == "freshdesk-key:X"
        assert first.url.params["per_page"] == "100"
        known = quota.quota_of(module.instance("freshdesk"), None)
        assert (known.remaining, known.limit) == (48, 50)


SQUARE_HOOK_KEY = "square-signature-key"


def _square_signature(url, body):
    return base64.b64encode(hmac.new(SQUARE_HOOK_KEY.encode(), (url + body).encode(), hashlib.sha256).digest()).decode()


class TestSquare:
    # 30 days ahead, as Square gives it: a past expires_at is read as no expiry
    TOKEN = {"access_token": "EAAA-1", "token_type": "bearer",
             "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 30 * 86400)),
             "merchant_id": "ML1", "refresh_token": "sq-r"}

    async def _connected(self, env, provider, monkeypatch, settings=None):
        monkeypatch.setenv("KIRAK_INTEGRATION_SQUARE_WEBHOOK_SECRET", SQUARE_HOOK_KEY)
        module = _module(env, monkeypatch, "square", {"settings": settings} if settings else None)
        provider.answers["/oauth2/token"] = (200, self.TOKEN)
        provider.answers["/v2/merchants/me"] = (200, {"merchant": {"id": "ML1", "business_name": "Acme Cafe"}})
        opened, result = await _connect(module, "square")
        assert result["status"] == "connected", result
        return module, opened

    async def test_connect_reads_the_merchant(self, env, provider, user_context, monkeypatch):
        module, opened = await self._connected(env, provider, monkeypatch)
        assert opened["authorize_url"].startswith("https://connect.squareup.com/oauth2/authorize?")
        assert query(opened["authorize_url"], "scope") == "MERCHANT_PROFILE_READ PAYMENTS_READ"
        sent = json.loads(_sent(provider, "/oauth2/token").content)
        assert sent["client_id"] == "square-client" and sent["client_secret"] == "square-secret"
        row = _row(module)
        assert (row["account_id"], row["account_label"]) == ("ML1", "Acme Cafe")

    async def test_the_sandbox_host(self, env, provider, user_context, monkeypatch):
        module, opened = await self._connected(env, provider, monkeypatch, {"host": "connect.squareupsandbox.com"})
        assert opened["authorize_url"].startswith("https://connect.squareupsandbox.com/")
        assert _sent(provider, "/v2/merchants/me").url.host == "connect.squareupsandbox.com"

    async def test_a_signed_webhook_is_matched_to_the_seller(self, env, provider, user_context, monkeypatch):
        module, _ = await self._connected(env, provider, monkeypatch)
        url = "https://kirak.example/integrations/square/webhooks"
        body = json.dumps({"merchant_id": "ML1", "type": "payment.created", "event_id": "ev-1", "data": {}})
        delivery = {"integration": "square", "body": body, "method": "POST", "url": url,
                    "headers": {"x-square-hmacsha256-signature": _square_signature(url, body)}}
        first = await module.handle_webhook(delivery)
        assert first["data"]["event"] == "payment.created"
        assert module._kirak.rows("integration_webhook_events")[0]["connection_id"] == _row(module)["id"]
        assert (await module.handle_webhook(delivery))["data"]["duplicate"] is True

    async def test_a_webhook_through_a_proxy_is_accepted(self, env, provider, user_context, monkeypatch):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        module, _ = await self._connected(env, provider, monkeypatch)
        app = FastAPI()
        app.include_router(module.router(), prefix="/integrations")
        body = json.dumps({"merchant_id": "ML1", "type": "payment.created", "event_id": "ev-2"})
        # Square signs the public notification URL; the app behind its proxy is reached at an internal address.
        public = "https://kirak.example/integrations/square/webhooks"
        response = TestClient(app, base_url="http://127.0.0.1:8000").post(
            "/integrations/square/webhooks", content=body,
            headers={"x-square-hmacsha256-signature": _square_signature(public, body)})
        assert response.status_code == 200

    async def test_the_token_expiry_is_known(self, env, provider, user_context, monkeypatch):
        module, _ = await self._connected(env, provider, monkeypatch)
        assert _row(module)["expires_at"] is not None

    async def test_disconnect_revokes_the_grant(self, env, provider, user_context, monkeypatch):
        module, _ = await self._connected(env, provider, monkeypatch)
        provider.answers["/oauth2/revoke"] = (200, {"success": True})
        await module.disconnect({"integration": "square", "connection_id": _row(module)["id"]})
        revoke = _sent(provider, "/oauth2/revoke")
        assert revoke.headers["authorization"] == "Client square-secret"


class TestMailgun:
    async def test_calls_send_api_and_the_key(self, env, provider, monkeypatch):
        module = _key_module(env, monkeypatch, "mailgun")
        provider.answers["/v4/domains"] = (200, {"items": []})
        await module.get("mailgun", "/v4/domains")
        assert _basic(_sent(provider, "/v4/domains")) == "api:mailgun-key"

    async def test_the_eu_region_and_paging(self, env, provider, monkeypatch):
        module = _key_module(env, monkeypatch, "mailgun", {"host": "api.eu.mailgun.net"})

        def events(request):
            if request.url.params.get("page") == "2":
                return (200, {"items": [{"id": "e3"}], "paging": {"next": None}})
            return (200, {"items": [{"id": "e1"}, {"id": "e2"}],
                          "paging": {"next": "https://api.eu.mailgun.net/v3/acme.example/events?page=2"}})
        provider.answers["/v3/acme.example/events"] = (200, events)
        ids = [e["id"] async for e in module.paginate("mailgun", "/v3/acme.example/events")]
        assert ids == ["e1", "e2", "e3"] and provider.calls[0].url.host == "api.eu.mailgun.net"

    async def test_a_signed_event_is_accepted(self, env, provider, user_context, monkeypatch):
        module = _key_module(env, monkeypatch, "mailgun", webhook_secret="signing-key")
        ts, token = str(int(time.time())), "tok-1"
        signature = hmac.new(b"signing-key", (ts + token).encode(), hashlib.sha256).hexdigest()
        body = json.dumps({"signature": {"timestamp": ts, "token": token, "signature": signature},
                           "event-data": {"event": "delivered", "id": "ev-1"}})
        result = await module.handle_webhook({"integration": "mailgun", "body": body, "method": "POST",
                                              "url": "https://kirak.example/w", "headers": {}})
        assert result["data"]["event"] == "delivered"


class TestBitbucket:
    WORKSPACES = {"values": [{"workspace": {"slug": "acme", "name": "Acme"}},
                             {"workspace": {"slug": "side-project", "name": "Side Project"}}]}

    async def test_workspaces_are_sites_and_refresh_rotates(self, env, provider, user_context, monkeypatch):
        from datetime import timedelta

        from kirak.integrations.tokens import utc_now
        module = _module(env, monkeypatch, "bitbucket")
        provider.answers["/site/oauth2/access_token"] = (200, {"access_token": "bb-1", "token_type": "bearer",
                                                               "expires_in": 7200, "refresh_token": "bb-r1"})
        provider.answers["/2.0/user/workspaces"] = (200, self.WORKSPACES)
        provider.answers["/2.0/user"] = (200, {"uuid": "{u-1}", "display_name": "Ana Diaz"})
        opened, result = await _connect(module, "bitbucket")
        assert result["status"] == "connected", result
        assert "scope=" not in opened["authorize_url"]  # scopes are set on the consumer
        assert _basic(_sent(provider, "/site/oauth2/access_token")) == "bitbucket-client:bitbucket-secret"
        row = _row(module)
        assert (row["account_id"], row["account_label"]) == ("{u-1}", "Ana Diaz")
        assert row["site_id"] == "acme" and row["connection_values"] == {"workspace": "acme"}
        assert row["refresh_expires_at"] is not None  # 90 days, from the profile
        row.update(expires_at=utc_now() - timedelta(seconds=5), refreshed_at=utc_now() - timedelta(minutes=5))
        provider.answers["/site/oauth2/access_token"] = (200, {"access_token": "bb-2", "token_type": "bearer",
                                                               "expires_in": 7200, "refresh_token": "bb-r2"})
        provider.answers["/2.0/repositories/acme"] = (200, {"values": []})
        await module.get("bitbucket", "/repositories/acme")
        assert store.read_credentials(row)["refresh_token"] == "bb-r2"


def _rsa_pem():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    return key, pem


class TestOkta:
    DOMAIN = "acme.okta.com"

    def _module(self, env, monkeypatch, pem=None, token_auth=None):
        monkeypatch.delenv("KIRAK_INTEGRATION_OKTA_CLIENT_SECRET", raising=False)
        monkeypatch.delenv("KIRAK_INTEGRATION_OKTA_PRIVATE_KEY", raising=False)
        if pem:
            monkeypatch.setenv("KIRAK_INTEGRATION_OKTA_PRIVATE_KEY", pem)
        cfg = {"type": "oauth2", "profile": "okta", "client_id": "okta-client", "settings": {"domain": self.DOMAIN}}
        if token_auth:
            cfg["token_auth"] = token_auth
            monkeypatch.setenv("KIRAK_INTEGRATION_OKTA_CLIENT_SECRET", "okta-secret")
        return make_module(env, {"okta": cfg}, path=_project(env, "okta"))

    def _answers(self, provider):
        id_token = jwt.encode({"sub": "00u1", "email": "ana@example.com"}, "x" * 32, algorithm="HS256")
        provider.answers["/oauth2/v1/token"] = (200, {"access_token": "ok-1", "token_type": "Bearer",
                                                      "expires_in": 3600, "refresh_token": "ok-r",
                                                      "id_token": id_token})

    async def test_the_client_signs_a_jwt_and_the_account_comes_from_the_id_token(self, env, provider,
                                                                                    user_context, monkeypatch):
        key, pem = _rsa_pem()
        module = self._module(env, monkeypatch, pem)
        self._answers(provider)
        opened, result = await _connect(module, "okta")
        assert result["status"] == "connected", result
        assert set(query(opened["authorize_url"], "scope").split()) == {"openid", "email", "profile",
                                                                       "offline_access"}
        assert query(opened["authorize_url"], "code_challenge_method") == "S256"
        form = _form(_sent(provider, "/oauth2/v1/token"))
        assert "client_secret" not in form and form["code_verifier"]
        claims = jwt.decode(form["client_assertion"], key.public_key(), algorithms=["RS256"],
                            audience=f"https://{self.DOMAIN}/oauth2/v1/token")
        assert claims["iss"] == claims["sub"] == "okta-client"
        row = _row(module)
        assert (row["account_id"], row["account_label"]) == ("00u1", "ana@example.com")
        provider.answers["/oauth2/v1/revoke"] = (200, {})
        await module.disconnect({"integration": "okta", "connection_id": row["id"]})
        assert _form(_sent(provider, "/oauth2/v1/revoke"))["client_assertion"]

    async def test_an_instance_can_use_a_client_secret_instead(self, env, provider, user_context, monkeypatch):
        module = self._module(env, monkeypatch, token_auth="basic")
        self._answers(provider)
        _, result = await _connect(module, "okta")
        assert result["status"] == "connected", result
        assert _basic(_sent(provider, "/oauth2/v1/token")) == "okta-client:okta-secret"

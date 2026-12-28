# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Sixteen community profiles from the profile repo (kirak-io/kirak-integration-profiles), each run through the
module against a fake provider that answers with the shapes in the vendor's docs: the connect flow, the account
lookup, the connection check, one API call, the token refresh, and webhooks where the profile has them.

The profiles are read from the repo checkout (KIRAK_PROFILES_PATH, default ../kirak-integration-profiles) and
copied into a project's integrations/ folder, as an app would use them. Without the checkout the file is skipped.
Tests marked xfail name an LT item: the profile format or the module cannot do it yet."""
import base64
import hashlib
import hmac
import json
import os
import shutil
import time
from pathlib import Path

import pytest

from kirak.integrations import store
from tests.test_integrations.test_client_refresh import _age, _now
from tests.test_integrations.test_connect_flow import (  # noqa: F401  (fixtures)
    env, finish, make_module, open_link, provider, query, start, user_context,
)

CORE = Path(__file__).resolve().parents[2]
PROFILES = Path(os.environ.get("KIRAK_PROFILES_PATH") or CORE.parent / "kirak-integration-profiles") / "profiles"
BATCH = ["linear", "asana", "zendesk", "intercom", "pipedrive", "zoom", "box", "figma", "calendly", "gitlab",
         "linkedin", "typeform", "bamboohr", "posthog", "openai", "webflow"]

pytestmark = pytest.mark.skipif(not all((PROFILES / n / "profile.json").is_file() for n in BATCH),
                                reason=f"the profile repo is not checked out at {PROFILES.parent}")

HOOK_SECRET = "hook-secret-for-tests"


def _project(env, *names):
    folder = env / "integrations"
    folder.mkdir(exist_ok=True)
    for name in names:
        shutil.copy(PROFILES / name / "profile.json", folder / f"{name}.json")
    manifest = env / "kirak.json"
    manifest.write_text("{}", encoding="utf-8")
    return manifest


def _module(env, monkeypatch, name, extra=None, profile_type="oauth2"):
    monkeypatch.setenv(f"KIRAK_INTEGRATION_{name.upper()}_CLIENT_SECRET", f"{name}-secret")
    cfg = {"type": profile_type, "profile": name, **(extra or {})}
    if profile_type == "oauth2":
        cfg.setdefault("client_id", f"{name}-client")
    return make_module(env, {name: cfg}, path=_project(env, name))


async def _connect(module, name, connect=None, code="auth-code"):
    opened = await open_link(module, await start(module, name=name, connect=connect), name=name)
    result = await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name=name,
                          code=code)
    return opened, result


def _row(module):
    return module._kirak.rows("integration_connections")[0]


def _sent(provider, path):
    return next(r for r in provider.calls if r.url.path == path)


def _form(request):
    from urllib.parse import parse_qs
    return {k: v[0] for k, v in parse_qs(request.content.decode()).items()}


def _basic(request):
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    return base64.b64decode(value).decode() if scheme.lower() == "basic" else None


TOKEN = {"access_token": "at-1", "token_type": "Bearer", "expires_in": 3600, "refresh_token": "rt-1"}


async def _refresh(module, provider, name, path, answer, call_path, rotated):
    """Expire the token, make a call, and check the refresh: the new token is used, and the stored refresh token
    is the new one when the service rotates it, else the old one."""
    row = _row(module)
    row["refreshed_at"] = _now().replace(year=2000)
    _age(row, -10)
    provider.calls.clear()
    provider.answers[path] = (200, answer)
    await module.get(name, call_path)
    assert any(r.url.path == path for r in provider.calls), "no refresh request"
    call = next(r for r in provider.calls if r.url.path != path)
    assert call.headers["authorization"] == f"Bearer {answer['access_token']}"
    credentials = store.read_credentials(row)
    assert credentials["refresh_token"] == (answer["refresh_token"] if rotated else "rt-1")
    return next(r for r in provider.calls if r.url.path == path)


class TestLinear:
    async def test_connect_call_and_rotating_refresh(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "linear")
        provider.answers["/oauth/token"] = (200, {**TOKEN, "expires_in": 86399, "scope": "read"})
        provider.answers["/graphql"] = (200, {"data": {"viewer": {"id": "u1", "email": "ana@example.com"}}})
        opened, result = await _connect(module, "linear")
        assert result["status"] == "connected", result
        assert query(opened["authorize_url"], "scope") == "read"
        assert query(opened["authorize_url"], "code_challenge_method") == "S256"
        provider.calls.clear()
        response = await module.post("linear", "/graphql", json={"query": "{ viewer { id } }"})
        assert response.status_code == 200
        assert json.loads(_sent(provider, "/graphql").content) == {"query": "{ viewer { id } }"}
        await _refresh(module, provider, "linear", "/oauth/token",
                       {**TOKEN, "access_token": "at-2", "refresh_token": "rt-2"}, "/graphql", rotated=True)

    async def test_the_connection_names_its_account(self, env, provider, user_context, monkeypatch):
        """The account lookup is a GraphQL query, a POST with the profile's JSON body."""
        module = _module(env, monkeypatch, "linear")
        provider.answers["/oauth/token"] = (200, TOKEN)
        provider.answers["/graphql"] = (200, {"data": {"viewer": {"id": "u1", "email": "ana@example.com"}}})
        _, result = await _connect(module, "linear")
        assert result["status"] == "connected", result
        row = _row(module)
        assert row["account_id"] == "u1" and row["account_label"] == "ana@example.com"
        lookup = _sent(provider, "/graphql")
        assert lookup.method == "POST" and json.loads(lookup.content) == {"query": "{ viewer { id email } }"}

    async def test_the_connection_check_reads_graphql_errors(self, env, provider, user_context, monkeypatch):
        """Verify posts its query; a 200 whose errors list is not empty is a failure (api.errors)."""
        module = _module(env, monkeypatch, "linear")
        provider.answers["/oauth/token"] = (200, TOKEN)
        provider.answers["/graphql"] = (200, {"data": {"viewer": {"id": "u1", "email": "ana@example.com"}}})
        await _connect(module, "linear")
        row = _row(module)
        ok = await module.check_connection({"integration": "linear", "connection_id": row["id"]})
        assert ok["data"]["verified"] is True
        assert json.loads(provider.calls[-1].content) == {"query": "{ viewer { id } }"}
        provider.answers["/graphql"] = (200, {"data": None, "errors": [
            {"message": "Not allowed", "extensions": {"code": "FORBIDDEN"}}]})
        failed = await module.check_connection({"integration": "linear", "connection_id": row["id"]})
        assert failed["data"]["verified"] is False and failed["data"]["provider_error"] == "FORBIDDEN"

    async def test_a_signed_webhook_is_accepted(self, env, provider, user_context, monkeypatch):
        monkeypatch.setenv("KIRAK_INTEGRATION_LINEAR_WEBHOOK_SECRET", HOOK_SECRET)
        module = _module(env, monkeypatch, "linear")
        body = json.dumps({"action": "create", "type": "Issue", "organizationId": "org-1",
                           "webhookTimestamp": int(time.time() * 1000)})
        result = await module.handle_webhook({"integration": "linear", "body": body, "method": "POST",
                                              "url": "https://kirak.example/integrations/linear/webhooks",
                                              "headers": {"Linear-Signature": _hex(body),
                                                          "Linear-Timestamp": str(int(time.time() * 1000)),
                                                          "Linear-Event": "Issue", "Linear-Delivery": "d-1"}})
        assert result["data"]["event"] == "Issue.create"


def _hex(message, secret=HOOK_SECRET):
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


class TestAsana:
    async def test_the_account_comes_from_the_token_response(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "asana")
        provider.answers["/-/oauth_token"] = (200, {**TOKEN, "data": {"id": 1201, "gid": "1201",
                                                                      "name": "Ana", "email": "ana@example.com"}})
        _, result = await _connect(module, "asana")
        assert result["status"] == "connected", result
        row = _row(module)
        assert row["account_id"] == "1201" and row["account_label"] == "ana@example.com"
        assert _form(_sent(provider, "/-/oauth_token"))["client_secret"] == "asana-secret"
        provider.answers["/api/1.0/users/me"] = (200, {"data": {"gid": "1201"}})
        check = await module.check_connection({"integration": "asana", "connection_id": row["id"]})
        assert check["data"]["verified"] is True
        await _refresh(module, provider, "asana", "/-/oauth_token",
                       {"access_token": "at-2", "token_type": "bearer", "expires_in": 3600},
                       "/workspaces", rotated=False)

    async def test_pages_follow_next_page_offset(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "asana")
        provider.answers["/-/oauth_token"] = (200, {**TOKEN, "data": {"gid": "1"}})
        await _connect(module, "asana")

        def tasks(request):
            if request.url.params.get("offset") == "eyJ":
                return {"data": [{"gid": "3"}], "next_page": None}
            return {"data": [{"gid": "1"}, {"gid": "2"}], "next_page": {"offset": "eyJ", "path": "/tasks?offset=eyJ"}}
        provider.answers["/api/1.0/tasks"] = (200, tasks)
        items = [item async for item in module.paginate("asana", "/tasks")]
        assert [i["gid"] for i in items] == ["1", "2", "3"]


class TestZendesk:
    async def test_the_subdomain_reaches_every_url_including_refresh(self, env, provider, user_context,
                                                                    monkeypatch):
        module = _module(env, monkeypatch, "zendesk")
        provider.answers["/oauth/tokens"] = (200, {**TOKEN, "expires_in": 1800, "scope": "read"})
        provider.answers["/api/v2/users/me.json"] = (200, {"user": {"id": 99, "email": "agent@acme.example"}})
        opened, result = await _connect(module, "zendesk", connect={"subdomain": "acme"})
        assert opened["authorize_url"].startswith("https://acme.zendesk.com/oauth/authorizations/new?")
        assert result["status"] == "connected", result
        row = _row(module)
        assert row["account_id"] == "99" and row["connection_values"] == {"subdomain": "acme"}
        assert _sent(provider, "/oauth/tokens").url.host == "acme.zendesk.com"
        provider.answers["/api/v2/tickets.json"] = (200, {"tickets": []})
        refresh = await _refresh(module, provider, "zendesk", "/oauth/tokens",
                                 {**TOKEN, "access_token": "at-2", "refresh_token": "rt-2"},
                                 "/tickets.json", rotated=True)
        assert refresh.url.host == "acme.zendesk.com"

    async def test_a_subdomain_that_breaks_its_pattern_is_refused(self, env, provider, user_context, monkeypatch):
        from kirak.core.exceptions import KirakException
        module = _module(env, monkeypatch, "zendesk")
        with pytest.raises(KirakException) as refused:
            await start(module, name="zendesk", connect={"subdomain": "evil.example/x"})
        assert refused.value.code == "INTEGRATION_CONNECT_INVALID"


class TestIntercom:
    ME = {"type": "admin", "id": "991", "email": "admin@acme.example", "app": {"id_code": "abc123", "name": "Acme"}}

    async def test_a_token_that_never_expires(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "intercom")
        provider.answers["/auth/eagle/token"] = (200, {"token_type": "Bearer", "token": "ic-1",
                                                       "access_token": "ic-1"})
        provider.answers["/me"] = (200, self.ME)
        opened, result = await _connect(module, "intercom")
        assert result["status"] == "connected", result
        assert "scope" not in opened["authorize_url"].split("?")[1].split("&")[0]
        row = _row(module)
        assert row["expires_at"] is None and row["account_id"] == "abc123" and row["account_label"] == "Acme"
        provider.answers["/contacts"] = (200, {"data": []})
        await module.get("intercom", "/contacts")
        call = _sent(provider, "/contacts")
        assert call.url.host == "api.intercom.io" and call.headers["intercom-version"] == "2.11"

    async def test_an_eu_workspace_uses_the_eu_hosts(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "intercom", {"settings": {"app_host": "app.eu.intercom.com",
                                                                     "api_host": "api.eu.intercom.io"}})
        provider.answers["/auth/eagle/token"] = (200, {"token_type": "Bearer", "access_token": "ic-1"})
        provider.answers["/me"] = (200, self.ME)
        opened, result = await _connect(module, "intercom")
        assert opened["authorize_url"].startswith("https://app.eu.intercom.com/oauth?")
        assert result["status"] == "connected", result
        assert _sent(provider, "/auth/eagle/token").url.host == "api.eu.intercom.io"


class TestPipedrive:
    async def test_the_api_host_comes_from_the_token(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "pipedrive")
        provider.answers["/oauth/token"] = (200, {**TOKEN, "scope": "base,deals:read",
                                                  "api_domain": "https://acme.pipedrive.com"})
        provider.answers["/api/v1/users/me"] = (200, {"data": {"id": 5, "company_id": 77, "company_name": "Acme"}})
        _, result = await _connect(module, "pipedrive")
        assert result["status"] == "connected", result
        assert _basic(_sent(provider, "/oauth/token")) == "pipedrive-client:pipedrive-secret"
        row = _row(module)
        assert row["account_id"] == "77" and row["connection_values"] == {"api_domain": "https://acme.pipedrive.com"}
        provider.answers["/api/v2/deals"] = (200, {"data": []})
        await module.get("pipedrive", "/v2/deals")
        assert _sent(provider, "/api/v2/deals").url.host == "acme.pipedrive.com"
        await _refresh(module, provider, "pipedrive", "/oauth/token",
                       {**TOKEN, "access_token": "at-2", "refresh_token": "rt-1"}, "/v2/deals", rotated=False)

    async def test_an_api_domain_off_pipedrive_is_refused(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "pipedrive")
        provider.answers["/oauth/token"] = (200, {**TOKEN, "api_domain": "https://evil.example"})
        _, result = await _connect(module, "pipedrive")
        assert result["status"] != "connected" and module._kirak.rows("integration_connections") == []


class TestZoom:
    async def test_basic_auth_and_rotating_refresh(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "zoom")
        provider.answers["/oauth/token"] = (200, {**TOKEN, "scope": "user:read", "api_url": "https://api.zoom.us"})
        provider.answers["/v2/users/me"] = (200, {"id": "u1", "account_id": "acc-1", "email": "ana@example.com"})
        _, result = await _connect(module, "zoom")
        assert result["status"] == "connected", result
        assert _basic(_sent(provider, "/oauth/token")) == "zoom-client:zoom-secret"
        assert _row(module)["account_id"] == "acc-1"
        provider.answers["/v2/users/me/meetings"] = (200, {"meetings": []})
        await _refresh(module, provider, "zoom", "/oauth/token",
                       {**TOKEN, "access_token": "at-2", "refresh_token": "rt-2"}, "/users/me/meetings",
                       rotated=True)

    def _delivery(self, body, ts=None, signature=None):
        ts = ts or str(int(time.time()))
        sig = signature or "v0=" + _hex(f"v0:{ts}:{body}")
        return {"integration": "zoom", "body": body, "method": "POST",
                "url": "https://kirak.example/integrations/zoom/webhooks",
                "headers": {"x-zm-signature": sig, "x-zm-request-timestamp": ts}}

    async def test_a_signed_webhook_is_accepted(self, env, provider, user_context, monkeypatch):
        monkeypatch.setenv("KIRAK_INTEGRATION_ZOOM_WEBHOOK_SECRET", HOOK_SECRET)
        module = _module(env, monkeypatch, "zoom")
        body = json.dumps({"event": "meeting.started", "payload": {"account_id": "acc-1"}})
        result = await module.handle_webhook(self._delivery(body))
        assert result["data"]["duplicate"] is False

    async def test_the_event_name_comes_from_the_body(self, env, provider, user_context, monkeypatch):
        """Zoom names the event in the body (event), not in a header."""
        monkeypatch.setenv("KIRAK_INTEGRATION_ZOOM_WEBHOOK_SECRET", HOOK_SECRET)
        module = _module(env, monkeypatch, "zoom")
        body = json.dumps({"event": "meeting.started", "payload": {"account_id": "acc-1"}})
        result = await module.handle_webhook(self._delivery(body))
        assert result["data"]["event"] == "meeting.started"

    async def test_the_url_validation_is_answered(self, env, provider, user_context, monkeypatch):
        """A signed endpoint.url_validation gets plainToken and its HMAC back, and is not recorded."""
        monkeypatch.setenv("KIRAK_INTEGRATION_ZOOM_WEBHOOK_SECRET", HOOK_SECRET)
        module = _module(env, monkeypatch, "zoom")
        body = json.dumps({"event": "endpoint.url_validation", "payload": {"plainToken": "pt-1"}})
        result = await module.handle_webhook(self._delivery(body))
        assert result["data"] == {"handshake": {"plainToken": "pt-1", "encryptedToken": _hex("pt-1")}}
        assert module._kirak.rows("integration_webhook_events") == []

    async def test_an_unsigned_url_validation_is_refused(self, env, provider, user_context, monkeypatch):
        """Answering without the signature would sign any text the caller chose."""
        from kirak.core.webhooks import WebhookRejected
        monkeypatch.setenv("KIRAK_INTEGRATION_ZOOM_WEBHOOK_SECRET", HOOK_SECRET)
        module = _module(env, monkeypatch, "zoom")
        body = json.dumps({"event": "endpoint.url_validation", "payload": {"plainToken": "v0:1:{}"}})
        delivery = self._delivery(body)
        delivery["headers"] = {k: v for k, v in delivery["headers"].items() if k.lower() != "x-zm-signature"}
        with pytest.raises(WebhookRejected):
            await module.handle_webhook(delivery)

    async def test_the_route_answers_with_zooms_own_json(self, env, provider, user_context, monkeypatch):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        monkeypatch.setenv("KIRAK_INTEGRATION_ZOOM_WEBHOOK_SECRET", HOOK_SECRET)
        module = _module(env, monkeypatch, "zoom")
        app = FastAPI()
        app.include_router(module.router(), prefix="/integrations")
        body = json.dumps({"event": "endpoint.url_validation", "payload": {"plainToken": "pt-2"}})
        delivery = self._delivery(body)
        response = TestClient(app, base_url="https://kirak.example").post(
            "/integrations/zoom/webhooks", content=body, headers=delivery["headers"])
        assert response.status_code == 200
        assert response.json() == {"plainToken": "pt-2", "encryptedToken": _hex("pt-2")}


class TestBox:
    async def test_uploads_reach_the_upload_host(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "box")
        provider.answers["/oauth2/token"] = (200, TOKEN)
        provider.answers["/2.0/users/me"] = (200, {"id": "11", "login": "ana@example.com"})
        _, result = await _connect(module, "box")
        assert result["status"] == "connected", result
        assert _row(module)["account_label"] == "ana@example.com"
        provider.answers["/api/2.0/files/content"] = (201, {"entries": [{"id": "f1"}]})
        async with module.client("box") as api:
            response = await api.post("https://upload.box.com/api/2.0/files/content", content=b"x")
        assert response.status_code == 201
        await _refresh(module, provider, "box", "/oauth2/token",
                       {**TOKEN, "access_token": "at-2", "refresh_token": "rt-2"}, "/folders/0/items",
                       rotated=True)


class TestFigma:
    async def test_a_separate_refresh_endpoint_that_keeps_the_refresh_token(self, env, provider, user_context,
                                                                           monkeypatch):
        module = _module(env, monkeypatch, "figma")
        provider.answers["/v1/oauth/token"] = (200, {"user_id_string": "123", "access_token": "at-1",
                                                     "token_type": "bearer", "expires_in": 7776000,
                                                     "refresh_token": "rt-1"})
        provider.answers["/v1/me"] = (200, {"id": "123", "email": "ana@example.com", "handle": "ana"})
        opened, result = await _connect(module, "figma")
        assert result["status"] == "connected", result
        assert query(opened["authorize_url"], "scope") == "current_user:read,file_content:read"
        assert _basic(_sent(provider, "/v1/oauth/token")) == "figma-client:figma-secret"
        await _refresh(module, provider, "figma", "/v1/oauth/refresh",
                       {"access_token": "at-2", "token_type": "bearer", "expires_in": 7776000},
                       "/files/abc", rotated=False)


class TestCalendly:
    SECRET = "calendly-signing-key"

    def _delivery(self, body, ts=None, signature=None):
        ts = str(ts if ts is not None else int(time.time()))
        digest = hmac.new(self.SECRET.encode(), f"{ts}.{body}".encode(), hashlib.sha256).hexdigest()
        return {"integration": "calendly", "body": body, "method": "POST",
                "url": "https://kirak.example/integrations/calendly/webhooks",
                "headers": {"Calendly-Webhook-Signature": signature or f"t={ts},v1={digest}"}}

    async def test_a_t_v1_signed_webhook_is_accepted_and_named(self, env, provider, user_context, monkeypatch):
        """The time and the digest come from one header; the event from the body."""
        monkeypatch.setenv("KIRAK_INTEGRATION_CALENDLY_WEBHOOK_SECRET", self.SECRET)
        module = _module(env, monkeypatch, "calendly")
        body = json.dumps({"event": "invitee.created", "payload": {"email": "ana@example.com"}})
        result = await module.handle_webhook(self._delivery(body))
        assert result["data"]["duplicate"] is False and result["data"]["event"] == "invitee.created"

    async def test_a_forged_or_late_webhook_is_refused(self, env, provider, user_context, monkeypatch):
        from kirak.core.exceptions import KirakException
        monkeypatch.setenv("KIRAK_INTEGRATION_CALENDLY_WEBHOOK_SECRET", self.SECRET)
        module = _module(env, monkeypatch, "calendly")
        body = json.dumps({"event": "invitee.created"})
        for delivery in (self._delivery(body, signature=f"t={int(time.time())},v1={'0' * 64}"),
                         self._delivery(body, ts=int(time.time()) - 3600)):
            with pytest.raises(KirakException):
                await module.handle_webhook(delivery)
        assert module._kirak.rows("integration_webhook_events") == []

    async def test_connect_and_rotating_refresh(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "calendly")
        provider.answers["/oauth/token"] = (200, {**TOKEN, "expires_in": 7200,
                                                  "owner": "https://api.calendly.com/users/AAA",
                                                  "organization": "https://api.calendly.com/organizations/BBB"})
        provider.answers["/users/me"] = (200, {"resource": {"uri": "https://api.calendly.com/users/AAA",
                                                            "email": "ana@example.com"}})
        _, result = await _connect(module, "calendly")
        assert result["status"] == "connected", result
        assert _row(module)["account_id"] == "https://api.calendly.com/users/AAA"
        await _refresh(module, provider, "calendly", "/oauth/token",
                       {**TOKEN, "access_token": "at-2", "refresh_token": "rt-2"}, "/scheduled_events",
                       rotated=True)


class TestGitLab:
    async def test_gitlab_com_by_default(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "gitlab")
        provider.answers["/oauth/token"] = (200, {**TOKEN, "expires_in": 7200, "scope": "read_user read_api"})
        provider.answers["/api/v4/user"] = (200, {"id": 5, "username": "ana"})
        opened, result = await _connect(module, "gitlab")
        assert opened["authorize_url"].startswith("https://gitlab.com/oauth/authorize?")
        assert result["status"] == "connected", result
        assert _row(module)["account_label"] == "ana"

    async def test_a_self_managed_host(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "gitlab", {"settings": {"host": "git.acme.example"}})
        provider.answers["/oauth/token"] = (200, {**TOKEN, "scope": "read_user read_api"})
        provider.answers["/api/v4/user"] = (200, {"id": 5, "username": "ana"})
        opened, result = await _connect(module, "gitlab")
        assert opened["authorize_url"].startswith("https://git.acme.example/oauth/authorize?")
        assert result["status"] == "connected", result
        provider.answers["/api/v4/projects"] = (200, [])
        await module.get("gitlab", "/projects")
        assert _sent(provider, "/api/v4/projects").url.host == "git.acme.example"
        await _refresh(module, provider, "gitlab", "/oauth/token",
                       {**TOKEN, "access_token": "at-2", "refresh_token": "rt-2"}, "/projects", rotated=True)

    async def test_a_token_webhook_is_checked(self, env, provider, user_context, monkeypatch):
        """GitLab sends the secret itself in X-Gitlab-Token."""
        from kirak.core.exceptions import KirakException
        monkeypatch.setenv("KIRAK_INTEGRATION_GITLAB_WEBHOOK_SECRET", HOOK_SECRET)
        module = _module(env, monkeypatch, "gitlab")
        body = json.dumps({"object_kind": "merge_request", "object_attributes": {"action": "open"}})

        def delivery(token, uuid="d-1"):
            return {"integration": "gitlab", "body": body, "method": "POST",
                    "url": "https://kirak.example/integrations/gitlab/webhooks",
                    "headers": {"X-Gitlab-Token": token, "X-Gitlab-Event": "Merge Request Hook",
                                "X-Gitlab-Event-UUID": uuid}}
        result = await module.handle_webhook(delivery(HOOK_SECRET))
        assert result["data"]["event"] == "Merge Request Hook.open" and result["data"]["duplicate"] is False
        with pytest.raises(KirakException):
            await module.handle_webhook(delivery("wrong", uuid="d-2"))


class TestLinkedIn:
    async def test_an_openid_member_with_no_refresh(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "linkedin")
        provider.answers["/oauth/v2/accessToken"] = (200, {"access_token": "li-1", "expires_in": 5184000,
                                                           "scope": "email,openid,profile"})
        provider.answers["/v2/userinfo"] = (200, {"sub": "abc", "email": "ana@example.com", "name": "Ana"})
        opened, result = await _connect(module, "linkedin")
        assert result["status"] == "connected", result
        assert query(opened["authorize_url"], "scope") == "openid profile email"
        row = _row(module)
        assert row["account_id"] == "abc" and row["account_label"] == "ana@example.com"
        check = await module.check_connection({"integration": "linkedin", "connection_id": row["id"]})
        assert check["data"]["verified"] is True and check["data"]["missing_scopes"] == []


class TestTypeform:
    async def test_the_offline_scope_and_the_eu_host(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "typeform", {"settings": {"api_host": "api.eu.typeform.com"}})
        provider.answers["/oauth/token"] = (200, {**TOKEN, "expires_in": 604800})
        provider.answers["/me"] = (200, {"user_id": "u1", "email": "ana@example.com"})
        opened, result = await _connect(module, "typeform")
        assert opened["authorize_url"].startswith("https://api.eu.typeform.com/oauth/authorize?")
        assert "offline" in query(opened["authorize_url"], "scope").split(" ")
        assert result["status"] == "connected", result
        await _refresh(module, provider, "typeform", "/oauth/token",
                       {**TOKEN, "access_token": "at-2", "refresh_token": "rt-2"}, "/forms", rotated=True)
        assert _sent(provider, "/forms").url.host == "api.eu.typeform.com"

    async def test_a_base64_signed_webhook_is_accepted(self, env, provider, user_context, monkeypatch):
        monkeypatch.setenv("KIRAK_INTEGRATION_TYPEFORM_WEBHOOK_SECRET", HOOK_SECRET)
        module = _module(env, monkeypatch, "typeform")
        body = json.dumps({"event_id": "e1", "event_type": "form_response", "form_response": {}})
        digest = hmac.new(HOOK_SECRET.encode(), body.encode(), hashlib.sha256).digest()
        result = await module.handle_webhook({
            "integration": "typeform", "body": body, "method": "POST",
            "url": "https://kirak.example/integrations/typeform/webhooks",
            "headers": {"Typeform-Signature": "sha256=" + base64.b64encode(digest).decode()}})
        assert result["data"]["duplicate"] is False and result["data"]["event"] == "form_response"
        assert module._kirak.rows("integration_webhook_events")[0]["delivery_id"] == "e1"  # From the body


class TestBambooHR:
    async def test_a_company_host_json_token_body_and_refresh(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "bamboohr")
        provider.answers["/token.php"] = (200, {**TOKEN, "id_token": "x", "companyDomain": "acme"})
        opened, result = await _connect(module, "bamboohr", connect={"company": "acme"})
        assert opened["authorize_url"].startswith("https://acme.bamboohr.com/authorize.php?")
        assert query(opened["authorize_url"], "request") == "authorize"
        assert result["status"] == "connected", result
        token = _sent(provider, "/token.php")
        assert token.url.params["request"] == "token" and token.url.host == "acme.bamboohr.com"
        assert json.loads(token.content)["client_secret"] == "bamboohr-secret"
        assert _row(module)["account_id"] == "acme"
        provider.answers["/api/v1/employees/directory"] = (200, {"employees": []})
        refresh = await _refresh(module, provider, "bamboohr", "/token.php",
                                 {**TOKEN, "access_token": "at-2"}, "/employees/directory", rotated=False)
        assert refresh.url.host == "acme.bamboohr.com"


class TestApiKeys:
    async def test_posthog_saves_a_key_after_its_verify_request(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "posthog", {"key_owner": "user", "settings": {"host": "eu.posthog.com"}},
                         profile_type="api_key")
        provider.answers["/api/users/@me/"] = (200, {"uuid": "u1", "email": "ana@example.com"})
        saved = await module.save_key({"integration": "posthog", "api_key": "phx_testkey1234"})
        assert saved["data"]["status"] == "saved"
        verify = _sent(provider, "/api/users/@me/")
        assert verify.url.host == "eu.posthog.com" and verify.headers["authorization"] == "Bearer phx_testkey1234"

    async def test_openai_saves_a_users_own_key(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "openai", {"key_owner": "user"}, profile_type="api_key")
        provider.answers["/v1/models"] = (200, {"data": []})
        saved = await module.save_key({"integration": "openai", "api_key": "sk-test-abcdef"})
        assert saved["data"]["status"] == "saved"
        provider.answers["/v1/responses"] = (200, {"id": "resp_1"})
        response = await module.post("openai", "/responses", json={"model": "x", "input": "hi"})
        assert response.status_code == 200
        assert _sent(provider, "/v1/responses").headers["authorization"] == "Bearer sk-test-abcdef"

    async def test_a_refused_openai_key_is_not_saved(self, env, provider, user_context, monkeypatch):
        from kirak.core.exceptions import KirakException
        module = _module(env, monkeypatch, "openai", {"key_owner": "user"}, profile_type="api_key")
        provider.answers["/v1/models"] = (401, {"error": {"code": "invalid_api_key", "message": "bad"}})
        with pytest.raises(KirakException):
            await module.save_key({"integration": "openai", "api_key": "sk-bad"})
        assert module._kirak.rows("integration_connections") == []


class TestWebflow:
    async def test_a_token_with_no_expiry(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "webflow")
        provider.answers["/oauth/access_token"] = (200, {"access_token": "wf-1", "token_type": "bearer"})
        provider.answers["/v2/token/authorized_by"] = (200, {"id": "u1", "email": "ana@example.com"})
        _, result = await _connect(module, "webflow")
        assert result["status"] == "connected", result
        row = _row(module)
        assert row["expires_at"] is None and row["account_id"] == "u1"
        provider.answers["/v2/sites"] = (200, {"sites": []})
        assert (await module.get("webflow", "/sites")).status_code == 200

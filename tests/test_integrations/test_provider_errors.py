# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A profile's `api.errors` says how the provider reports a failure -- where its error name is,
a body field that is true on success (Slack answers 200 for errors), and which names mean "the token is no longer
good" or "a scope is missing". One classification drives the refresh, the connection check, the save-key check and
the proxy result."""
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from kirak.core.context import reset_user_context, set_user_context
from kirak.core.exceptions import KirakException
from kirak.integrations.profile_files import packaged_profiles
from kirak.integrations.provider_errors import ERROR, OK, SCOPE_MISSING, TOKEN_INVALID, classify
from tests.test_integrations.test_connect_flow import (  # noqa: F401  (fixtures)
    env, finish, make_module, open_link, provider, query, start,
)

SLACK_ERRORS = packaged_profiles()["slack"]["api"]["errors"]
ATLASSIAN_ERRORS = {"code_path": "message", "scope_missing": ["Unauthorized; scope does not match"]}


def _answer(status, body=None, headers=None):
    return httpx.Response(status, json=body if body is not None else {}, headers=headers or {})


class TestClassify:
    @pytest.mark.parametrize("response, errors, expected", [
        (_answer(200, {"id": 1}), {}, (OK, None)),
        (_answer(401), {}, (TOKEN_INVALID, None)),
        (_answer(401, headers={"WWW-Authenticate": 'Bearer error="insufficient_scope"'}), {},
         (SCOPE_MISSING, "insufficient_scope")),
        (_answer(401, headers={"WWW-Authenticate": 'Bearer error="invalid_token"'}), {}, (TOKEN_INVALID, "invalid_token")),
        (_answer(403, {"error": "forbidden_thing"}), {}, (ERROR, "forbidden_thing")),
        (httpx.Response(502, text="<html>bad gateway</html>"), {}, (ERROR, None)),
        (_answer(200, {"ok": True, "user": "U1"}), SLACK_ERRORS, (OK, None)),
        (_answer(200, {"ok": False, "error": "token_revoked"}), SLACK_ERRORS, (TOKEN_INVALID, "token_revoked")),
        (_answer(200, {"ok": False, "error": "missing_scope"}), SLACK_ERRORS, (SCOPE_MISSING, "missing_scope")),
        (_answer(200, {"ok": False, "error": "channel_not_found"}), SLACK_ERRORS, (ERROR, "channel_not_found")),
        (_answer(401, {"code": 401, "message": "Unauthorized; scope does not match"}), ATLASSIAN_ERRORS,
         (SCOPE_MISSING, "Unauthorized; scope does not match")),
        (_answer(401, {"code": 401, "message": "Unauthorized"}), ATLASSIAN_ERRORS, (TOKEN_INVALID, "Unauthorized")),
    ])
    def test_classify(self, response, errors, expected):
        answer = classify(response, errors)
        assert (answer.kind, answer.code) == expected

    def test_the_bundled_atlassian_profiles_name_their_scope_error(self):
        for name in ("jira", "confluence"):
            assert packaged_profiles()[name]["api"]["errors"] == ATLASSIAN_ERRORS


def _old(row):
    row["refreshed_at"] = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=5)


async def _connect_slack(module, provider):
    provider.answers["/api/oauth.v2.access"] = (200, {
        "ok": True, "authed_user": {"id": "U1", "access_token": "xoxp-user", "scope": "identify"},
        "team": {"id": "T012345", "name": "Acme"},
    })
    opened = await open_link(module, await start(module, name="slack"), name="slack")
    await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name="slack")
    row = module._kirak.rows("integration_connections")[0]
    _old(row)
    provider.calls.clear()
    return row


@pytest.fixture
def user():
    token = set_user_context({"user_id": 7, "role": "user"})
    yield 7
    reset_user_context(token)


@pytest.fixture
def slack(env):
    return make_module(env, {"slack": {"type": "oauth2", "profile": "slack", "client_id": "123.456"}})


class TestSlack:
    async def test_the_check_is_not_verified_when_slack_says_ok_false(self, slack, provider, user):
        """Slack answered 200 {"ok": false, "error": "not_authed"} and the check said verified."""
        row = await _connect_slack(slack, provider)
        provider.answers["/api/auth.test"] = (200, {"ok": False, "error": "not_authed"})
        result = (await slack.check_connection({"integration": "slack", "connection_id": row["id"]}))["data"]
        assert result["verified"] is False and result["http_status"] == 200
        assert result["provider_error"] == "not_authed"

    async def test_the_check_is_verified_when_slack_says_ok_true(self, slack, provider, user):
        row = await _connect_slack(slack, provider)
        provider.answers["/api/auth.test"] = (200, {"ok": True, "user_id": "U1"})
        result = (await slack.check_connection({"integration": "slack", "connection_id": row["id"]}))["data"]
        assert result["verified"] is True and result["provider_error"] is None

    async def test_a_revoked_token_in_a_200_asks_for_a_reconnect(self, slack, provider, user):
        row = await _connect_slack(slack, provider)
        provider.answers["/api/conversations.list"] = (200, {"ok": False, "error": "token_revoked"})
        with pytest.raises(KirakException) as refused:
            async with slack.client("slack") as api:
                await api.get("/conversations.list")
        assert refused.value.code == "INTEGRATION_NEEDS_REAUTH"
        assert row["status"] == "needs_reauth" and row["last_error"] == "token_revoked"

    async def test_a_missing_scope_in_a_200_leaves_the_connection_alone(self, slack, provider, user):
        row = await _connect_slack(slack, provider)
        provider.answers["/api/chat.postMessage"] = (200, {"ok": False, "error": "missing_scope"})
        async with slack.client("slack") as api:
            response = await api.post("/chat.postMessage", json={"channel": "C1", "text": "hi"})
        assert response.json()["error"] == "missing_scope"
        assert row["status"] == "active"

    async def test_the_proxy_result_names_the_providers_error(self, slack, provider, user):
        await _connect_slack(slack, provider)
        provider.answers["/api/conversations.info"] = (200, {"ok": False, "error": "channel_not_found"})
        result = (await slack.proxy("get", {"integration": "slack", "path": "/conversations.info", "query": {},
                                            "body": None}))["data"]
        assert result["status"] == 200 and result["provider_error"] == "channel_not_found"
        provider.answers["/api/conversations.info"] = (200, {"ok": True})
        result = (await slack.proxy("get", {"integration": "slack", "path": "/conversations.info", "query": {},
                                            "body": None}))["data"]
        assert result["provider_error"] is None


def _project_profile(tmp_path, name, auth, errors, verify=None):
    directory = tmp_path / "integrations"
    directory.mkdir(exist_ok=True)
    profile = {"profile_version": 1, "name": name, "title": name, "docs_url": f"https://docs.{name}.example",
               "auth": auth, "api": {"base_url": f"https://api.{name}.example", "errors": errors},
               "secrets": {"api_key": {"label": "API key", "where": "Settings > API keys"}} if auth["type"] == "api_key" else {"client_secret": {"label": "Client secret", "where": "Developer console > your app"}}}
    if verify:
        profile["verify"] = verify
    (directory / f"{name}.json").write_text(json.dumps(profile), encoding="utf-8")


class TestScopeMissingIsNotRefreshed:
    async def test_atlassians_plain_401_for_a_scope_costs_no_refresh(self, tmp_path, env, provider, user):
        """With the profile naming the message, even an old token is not refreshed for it."""
        _project_profile(tmp_path, "atl", {"type": "oauth2", "authorize_url": "https://auth.atl.example/authorize",
                                           "token_url": "https://auth.atl.example/token"}, ATLASSIAN_ERRORS)
        module = make_module(tmp_path, {"atl": {"type": "oauth2", "profile": "atl", "client_id": "c"}},
                             path=str(tmp_path / "kirak.json"))
        provider.answers["/token"] = (200, {"access_token": "t1", "token_type": "bearer", "refresh_token": "r1"})
        opened = await open_link(module, await start(module, name="atl"), name="atl")
        await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name="atl")
        row = module._kirak.rows("integration_connections")[0]
        _old(row)
        provider.calls.clear()
        provider.answers["/rest/api/3/myself"] = (401, {"code": 401, "message": "Unauthorized; scope does not match"})
        async with module.client("atl") as api:
            assert (await api.get("/rest/api/3/myself")).status_code == 401
        assert [r.url.path for r in provider.calls] == ["/rest/api/3/myself"]
        assert row["version"] == 1 and row["status"] == "active"


class TestSaveKey:
    async def test_a_key_refused_in_a_200_is_not_saved(self, tmp_path, env, provider, user):
        _project_profile(tmp_path, "slacky", {"type": "api_key", "key": {"in": "header", "name": "Authorization",
                                                                          "prefix": "Bearer "}},
                         SLACK_ERRORS, verify={"method": "GET", "path": "/auth.test"})
        module = make_module(tmp_path, {"slacky": {"type": "api_key", "profile": "slacky", "key_owner": "user"}},
                             path=str(tmp_path / "kirak.json"))
        provider.answers["/auth.test"] = (200, {"ok": False, "error": "invalid_auth"})
        with pytest.raises(KirakException) as refused:
            await module.save_key({"integration": "slacky", "api_key": "xoxb-1234567890abcdef"})
        assert refused.value.code == "INTEGRATION_KEY_INVALID"
        assert module._kirak.rows("integration_connections") == []


async def _connect_shopify(module, provider):
    provider.answers["/admin/oauth/access_token"] = (200, {"access_token": "shpat_token", "scope": "write_products"})
    opened = await open_link(module, await start(module, name="shopify", connect={"shop": "kirak-lt"}),
                             name="shopify")
    await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name="shopify")
    row = module._kirak.rows("integration_connections")[0]
    _old(row)
    provider.calls.clear()
    return row


class TestTokenPlacement:
    """An oauth2 profile's auth.key says where the access token goes (Shopify: X-Shopify-Access-Token)."""

    async def test_shopify_gets_its_token_in_its_own_header(self, env, provider, user, monkeypatch):
        monkeypatch.setenv("KIRAK_INTEGRATION_SHOPIFY_CLIENT_SECRET", "shp-secret")
        module = make_module(env, {"shopify": {"type": "oauth2", "profile": "shopify", "client_id": "shp-app"}})
        await _connect_shopify(module, provider)
        provider.answers["/admin/api/2025-01/shop.json"] = (200, {"shop": {"name": "kirak-lt"}})
        async with module.client("shopify") as api:
            assert (await api.get("/shop.json")).status_code == 200
        sent = next(r for r in provider.calls if r.url.path == "/admin/api/2025-01/shop.json")
        assert sent.headers["x-shopify-access-token"] == "shpat_token"
        assert "authorization" not in sent.headers
        assert sent.url.host == "kirak-lt.myshopify.com"

    async def test_the_connect_lookups_place_the_token_as_the_profile_says(self, tmp_path, env, provider, user):
        directory = tmp_path / "integrations"
        directory.mkdir()
        (directory / "placed.json").write_text(json.dumps({
            "profile_version": 1, "name": "placed", "title": "Placed", "docs_url": "https://docs.placed.example",
            "auth": {"type": "oauth2", "authorize_url": "https://auth.placed.example/authorize",
                     "token_url": "https://auth.placed.example/token",
                     "key": {"in": "header", "name": "X-Access-Token"}},
            "api": {"base_url": "https://api.placed.example"}, "secrets": {"client_secret": {"label": "Client secret", "where": "Developer console > your app"}},
            "account": {"from": "request", "url": "https://api.placed.example/me", "id": "id"},
        }), encoding="utf-8")
        module = make_module(tmp_path, {"placed": {"type": "oauth2", "profile": "placed", "client_id": "c"}},
                             path=str(tmp_path / "kirak.json"))
        provider.answers["/token"] = (200, {"access_token": "placed-token", "token_type": "bearer"})
        provider.answers["/me"] = (200, {"id": "u1"})
        opened = await open_link(module, await start(module, name="placed"), name="placed")
        result = await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name="placed")
        assert result["status"] == "connected", result
        lookup = next(r for r in provider.calls if r.url.path == "/me")
        assert lookup.headers["x-access-token"] == "placed-token" and "authorization" not in lookup.headers


class TestOne401IsConfirmed:
    """A connection without a refresh token is not ended by one 401 when its verify request still works
    (a wrong header, an endpoint outside the grant, a glitch); a 401 there too ends it."""

    async def _connected_without_refresh(self, env, provider):
        from tests.test_integrations.test_connect_flow import GITHUB, connect_github
        module = make_module(env, {"github": GITHUB})
        await connect_github(module, provider)
        row = module._kirak.rows("integration_connections")[0]
        _old(row)
        provider.calls.clear()
        return module, row

    async def test_a_401_with_a_working_token_leaves_the_connection(self, env, provider, user):
        module, row = await self._connected_without_refresh(env, provider)
        provider.answers["/orgs/acme/audit-log"] = (401, {"message": "Requires authentication"})
        provider.answers["/user"] = (200, {"id": 42})
        async with module.client("github") as api:
            assert (await api.get("/orgs/acme/audit-log")).status_code == 401
        assert row["status"] == "active"
        assert [r.url.path for r in provider.calls] == ["/orgs/acme/audit-log", "/user"]

    async def test_a_401_on_the_verify_request_too_ends_the_connection(self, env, provider, user):
        module, row = await self._connected_without_refresh(env, provider)
        provider.answers["/repos/o/r"] = (401, {"message": "Bad credentials"})
        provider.answers["/user"] = (401, {"message": "Bad credentials"})
        with pytest.raises(KirakException) as refused:
            async with module.client("github") as api:
                await api.get("/repos/o/r")
        assert refused.value.code == "INTEGRATION_NEEDS_REAUTH"
        assert row["status"] == "needs_reauth"


def test_a_numeric_code_is_matched_as_its_text():
    """Meta's error.code 190 and Smartsheet's errorCode 1002 are numbers; profiles list them as "190"."""
    import httpx

    from kirak.integrations.provider_errors import TOKEN_INVALID, classify
    response = httpx.Response(400, json={"error": {"code": 190, "message": "expired"}})
    answer = classify(response, {"code_path": "error.code", "token_invalid": ["190"]})
    assert answer.kind == TOKEN_INVALID and answer.code == "190"

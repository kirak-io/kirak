# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The authenticated client, the refresh of a token (proactive and after a 401),
its single flight in one process and across workers, the failure table, and last_used_at. Against the fake
provider of test_connect_flow; the two-worker test on real databases is in test_refresh_integration.py."""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from kirak.core.context import reset_user_context, set_user_context
from kirak.core.exceptions import KirakException
from kirak.integrations import refresh, store
from kirak.integrations.operations.calls import check_path
from tests.test_integrations.test_connect_flow import (  # noqa: F401  (fixtures)
    GITHUB, KEY as KEY_OF_TESTS, env, github_answers, make_module, provider, query, connect_github, open_link, start, finish,
)

FUTURE = timedelta(hours=1)


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


@pytest.fixture
def user():
    token = set_user_context({"user_id": 7, "role": "user"})
    yield 7
    reset_user_context(token)


async def _connected(module, provider):
    """A connected GitHub row that also has a refresh token, so it can be refreshed (github's real tokens have
    none; a row without one needs reauthorization once it is near expiry, which a test covers)."""
    await connect_github(module, provider)
    row = module._kirak.rows("integration_connections")[0]
    _seal(row, {"access_token": "gho_test", "refresh_token": "rt-1", "token_type": "bearer"})
    # Made a while ago: a token issued in the last minute is not refreshed after a 401 (tested below).
    row["refreshed_at"] = _now() - timedelta(minutes=5)
    provider.calls.clear()  # the connect's own token and account requests are not the ones a test checks
    return row


def _seal(row, credentials):
    from kirak.core.crypto import encrypt
    row["credentials"] = encrypt(credentials, store.row_aad(row))


def _age(row, seconds):
    """Make the access token expire in `seconds` (negative: already expired)."""
    row["expires_at"] = _now() + timedelta(seconds=seconds)


def _refresh_answer(provider, access="gho_new", status=200, body=None):
    provider.answers["/login/oauth/access_token"] = (status, body if body is not None else {
        "access_token": access, "token_type": "bearer", "scope": "repo,read:org",
    })


ACME_PROFILE = {
    "profile_version": 1, "name": "acme", "title": "Acme", "docs_url": "https://docs.acme.example",
    "auth": {"type": "oauth2", "authorize_url": "https://acme.example/authorize",
             "token_url": "https://acme.example/token"},
    "secrets": {"client_secret": {"label": "Client secret", "where": "Developer console > your app"}},
    "connection": {"org_id": {"from": "token", "path": "org", "pattern": "^[0-9]+$"}},
    "account": {"from": "token", "id": "sub"},
    "api": {"base_url": "https://api.acme.example", "default_params": {"organization_id": "{connection.org_id}"}},
}


def _acme_module(env):
    """A project with the acme profile above (api.default_params), connected through its own OAuth flow."""
    folder = env / "integrations"
    folder.mkdir(exist_ok=True)
    (folder / "acme.json").write_text(json.dumps(ACME_PROFILE), encoding="utf-8")
    (env / "kirak.json").write_text("{}", encoding="utf-8")
    return make_module(env, {"acme": {"type": "oauth2", "profile": "acme", "client_id": "acme-client"}},
                       path=env / "kirak.json")


async def _acme_connected(module, provider, monkeypatch, org="42"):
    monkeypatch.setenv("KIRAK_INTEGRATION_ACME_CLIENT_SECRET", "acme-secret")
    provider.answers["/token"] = (200, {"access_token": "at-1", "token_type": "bearer", "org": org, "sub": "u-1"})
    ticket = await start(module, name="acme")
    opened = await open_link(module, ticket, name="acme")
    state = query(opened["authorize_url"], "state")
    result = await finish(module, state, opened["state_cookie"], name="acme")
    assert result["status"] == "connected", result
    provider.calls.clear()


class TestClient:
    async def test_the_call_carries_the_connections_token(self, env, provider, user):
        module = make_module(env, {"github": GITHUB})
        await _connected(module, provider)
        provider.answers["/user"] = (200, {"login": "octo"})
        async with module.client("github") as api:
            response = await api.get("/user")
        assert response.status_code == 200
        api_call = next(r for r in provider.calls if r.url.path == "/user")
        assert api_call.headers["authorization"] == "Bearer gho_test"
        assert str(api_call.url).startswith("https://api.github.com/user")

    @pytest.mark.parametrize("token_type", ["bearer", "user", "mac"])
    async def test_the_scheme_is_bearer_whatever_the_token_type(self, env, provider, user, token_type):
        """HubSpot refuses "bearer" and Slack's user token has token_type "user"; RFC 6750 names it Bearer."""
        module = make_module(env, {"github": GITHUB})
        row = await _connected(module, provider)
        _seal(row, {"access_token": "gho_test", "token_type": token_type})
        provider.answers["/user"] = (200, {"login": "octo"})
        async with module.client("github") as api:
            await api.get("/user")
        api_call = next(r for r in provider.calls if r.url.path == "/user")
        assert api_call.headers["authorization"] == "Bearer gho_test"

    async def test_the_profiles_default_headers_are_on_every_call(self, env, provider, user):
        """Notion refuses every call without its Notion-Version header; GitHub's profile names its own."""
        module = make_module(env, {"github": GITHUB})
        await _connected(module, provider)
        provider.answers["/user"] = (200, {"login": "octo"})
        async with module.client("github") as api:
            await api.get("/user")
            await api.get("/user", headers={"X-GitHub-Api-Version": "2099-01-01"})
        first, second = [r for r in provider.calls if r.url.path == "/user"]
        assert first.headers["x-github-api-version"] == "2022-11-28"
        assert first.headers["accept"] == "application/vnd.github+json"
        assert second.headers["x-github-api-version"] == "2099-01-01"  # the request's own header wins
        assert first.headers["authorization"] == "Bearer gho_test"

    async def test_the_profiles_default_params_are_on_every_call(self, env, provider, user, monkeypatch):
        """Zoho Books needs organization_id in the query of every call; api.default_params adds it."""
        module = _acme_module(env)
        await _acme_connected(module, provider, monkeypatch)
        provider.answers["/widgets"] = (200, [])
        async with module.client("acme") as api:
            await api.get("/widgets")
            await api.get("/widgets", params={"organization_id": "99"})
        first, second = [r for r in provider.calls if r.url.path == "/widgets"]
        assert first.url.params["organization_id"] == "42"
        assert second.url.params["organization_id"] == "99"  # the request's own query param wins

    async def test_the_shortcut_returns_the_response(self, env, provider, user):
        module = make_module(env, {"github": GITHUB})
        await _connected(module, provider)
        provider.answers["/user/repos"] = (200, [{"name": "kirak"}])
        response = await module.get("github", "/user/repos", params={"per_page": 1})
        assert response.json() == [{"name": "kirak"}]

    async def test_an_absolute_url_to_another_host_is_refused_before_sending(self, env, provider, user):
        module = make_module(env, {"github": GITHUB})
        await _connected(module, provider)
        async with module.client("github") as api:
            with pytest.raises(KirakException) as refused:
                await api.get("https://evil.example.org/steal")
        assert refused.value.code == "INTEGRATION_HOST_NOT_ALLOWED"
        assert all(r.url.host != "evil.example.org" for r in provider.calls)

    async def test_closing_a_call_keeps_the_shared_pool_open(self, env, provider, user):
        module = make_module(env, {"github": GITHUB})
        await _connected(module, provider)
        provider.answers["/user"] = (200, {})
        async with module.client("github") as first:
            await first.get("/user")
        transport = module.transport_for(module.instance("github"))
        assert transport is module.transport_for(module.instance("github"))
        async with module.client("github") as second:
            assert (await second.get("/user")).status_code == 200

    async def test_no_user_and_no_connection_is_refused(self, env, provider):
        module = make_module(env, {"github": GITHUB})
        with pytest.raises(KirakException) as refused:
            async with module.client("github"):
                pass
        assert refused.value.code == "INTEGRATION_USER_REQUIRED"

    async def test_a_user_without_a_connection_is_not_connected(self, env, provider, user):
        module = make_module(env, {"github": GITHUB})
        with pytest.raises(KirakException) as refused:
            async with module.client("github"):
                pass
        assert refused.value.code == "INTEGRATION_NOT_CONNECTED" and refused.value.status_code == 409

    async def test_several_connections_need_a_connection_id(self, env, provider, user):
        module = make_module(env, {"github": GITHUB})
        first = await _connected(module, provider)
        second = dict(first, id=99, account_id="43")
        _seal(second, {"access_token": "gho_second", "token_type": "bearer"})
        module._kirak.rows("integration_connections").append(second)
        with pytest.raises(KirakException) as refused:
            async with module.client("github"):
                pass
        assert refused.value.code == "INTEGRATION_CONNECTION_REQUIRED"
        provider.answers["/user"] = (200, {})
        async with module.client("github", connection_id=99) as api:
            assert (await api.get("/user")).status_code == 200

    async def test_a_connection_marked_for_reauthorization_is_refused_at_once(self, env, provider, user):
        module = make_module(env, {"github": GITHUB})
        row = await _connected(module, provider)
        row["status"] = "needs_reauth"
        with pytest.raises(KirakException) as refused:
            async with module.client("github"):
                pass
        assert refused.value.code == "INTEGRATION_NEEDS_REAUTH"

    async def test_the_dependency_yields_a_client_for_the_user(self, env, provider, user):
        module = make_module(env, {"github": GITHUB})
        await _connected(module, provider)
        provider.answers["/user"] = (200, {"login": "octo"})
        dependency = module.dependency("github")
        generator = dependency()
        api = await generator.__anext__()
        assert (await api.get("/user")).json() == {"login": "octo"}
        with pytest.raises(StopAsyncIteration):
            await generator.__anext__()

    async def test_last_used_is_written_at_most_once_a_minute(self, env, provider, user):
        module = make_module(env, {"github": GITHUB})
        row = await _connected(module, provider)
        provider.answers["/user"] = (200, {})
        await module.get("github", "/user")
        first = row["last_used_at"]
        await module.get("github", "/user")
        assert row["last_used_at"] == first and first is not None


class TestRefresh:
    async def test_a_token_near_expiry_is_refreshed_before_the_call(self, env, provider, user):
        module = make_module(env, {"github": GITHUB})
        row = await _connected(module, provider)
        _age(row, 30)
        _refresh_answer(provider, "gho_new")
        provider.answers["/user"] = (200, {})
        await module.get("github", "/user")
        api_call = next(r for r in provider.calls if r.url.path == "/user")
        assert api_call.headers["authorization"] == "Bearer gho_new"
        assert store.read_credentials(row)["access_token"] == "gho_new"
        assert row["version"] == 2 and row["expires_at"] is None  # the answer named no lifetime

    async def test_a_provider_that_omits_the_refresh_token_keeps_the_stored_one(self, env, provider, user):
        module = make_module(env, {"github": GITHUB})
        row = await _connected(module, provider)
        _age(row, 30)
        _refresh_answer(provider, body={"access_token": "gho_new", "token_type": "bearer"})
        provider.answers["/user"] = (200, {})
        await module.get("github", "/user")
        assert store.read_credentials(row)["refresh_token"] == "rt-1"

    async def test_a_401_is_retried_once_after_a_refresh(self, env, provider, user):
        from kirak.core.crypto import encrypt
        module = make_module(env, {"github": GITHUB})
        row = await _connected(module, provider)
        _seal(row, {"access_token": "gho_old", "refresh_token": "rt", "token_type": "bearer"})
        _refresh_answer(provider, "gho_new")

        def api(request):
            if request.headers["authorization"] == "Bearer gho_new":
                return 200, {"ok": True}
            return 401, {"message": "bad credentials"}

        provider.answers["/user"] = (401, api)
        async with module.client("github") as api_client:
            response = await api_client.get("/user")
        assert response.status_code == 200
        sent = [r.headers["authorization"] for r in provider.calls if r.url.path == "/user"]
        assert sent == ["Bearer gho_old", "Bearer gho_new"]

    async def test_a_refused_grant_ends_in_needs_reauth(self, env, provider, user):
        module = make_module(env, {"github": GITHUB})
        row = await _connected(module, provider)
        _age(row, 30)
        _refresh_answer(provider, status=400, body={"error": "invalid_grant"})
        with pytest.raises(KirakException) as refused:
            await module.get("github", "/user")
        assert refused.value.code == "INTEGRATION_NEEDS_REAUTH"
        assert row["status"] == "needs_reauth" and row["last_error"] == "invalid_grant"
        calls_before = len(provider.calls)
        with pytest.raises(KirakException):
            await module.get("github", "/user")
        assert len(provider.calls) == calls_before  # refused without asking the provider again

    async def test_a_401_for_a_missing_scope_is_not_refreshed(self, env, provider, user):
        """RFC 6750 says why in WWW-Authenticate; a missing scope is not an expired token."""
        module = make_module(env, {"github": GITHUB})
        row = await _connected(module, provider)
        provider.answers["/admin"] = (401, {"message": "no"},
                                      {"WWW-Authenticate": 'Bearer realm="api", error="insufficient_scope", scope="admin"'})
        async with module.client("github") as api:
            response = await api.get("/admin")
        assert response.status_code == 401
        assert [r.url.path for r in provider.calls] == ["/admin"]  # no refresh, no retry
        assert row["version"] == 1 and row["status"] == "active"

    async def test_a_401_with_invalid_token_is_refreshed(self, env, provider, user):
        module = make_module(env, {"github": GITHUB})
        await _connected(module, provider)
        _refresh_answer(provider, "gho_new")

        def api(request):
            if request.headers["authorization"] == "Bearer gho_new":
                return 200, {}
            return 401, {}, {"WWW-Authenticate": 'Bearer error="invalid_token"'}

        provider.answers["/user"] = (401, api)
        async with module.client("github") as client:
            assert (await client.get("/user")).status_code == 200

    async def test_no_second_refresh_within_a_minute(self, env, provider, user):
        """A token issued or refreshed in the last minute is not the reason for a 401 (Atlassian answers a
        missing scope with a plain 401); a page polling an endpoint outside the grant must not churn tokens."""
        module = make_module(env, {"github": GITHUB})
        row = await _connected(module, provider)
        row["refreshed_at"] = _now() - timedelta(seconds=20)
        provider.answers["/rest/api/3/myself"] = (401, {"message": "Unauthorized; scope does not match"})
        async with module.client("github") as api:
            for _ in range(3):
                assert (await api.get("/rest/api/3/myself")).status_code == 401
        assert all(r.url.path != "/login/oauth/access_token" for r in provider.calls)
        assert row["version"] == 1 and row["status"] == "active"

    @pytest.mark.parametrize("status, error", [
        (200, "bad_refresh_token"),   # GitHub refuses a revoked grant with HTTP 200
        (400, "vendor_specific_refusal"),
        (403, "access_denied"),
    ])
    async def test_a_named_refusal_ends_in_needs_reauth_whatever_the_status(self, env, provider, user, status, error):
        """RFC 6749 puts an error in a 400, but providers answer 200 or 403 too, with their own names. A refusal the
        provider names is not retried; only the known temporary errors are."""
        module = make_module(env, {"github": GITHUB})
        row = await _connected(module, provider)
        _age(row, 30)
        _refresh_answer(provider, status=status, body={"error": error, "error_description": "nope"})
        with pytest.raises(KirakException) as refused:
            await module.get("github", "/user")
        assert refused.value.code == "INTEGRATION_NEEDS_REAUTH"
        assert row["status"] == "needs_reauth" and row["last_error"] == error

    @pytest.mark.parametrize("status, error", [(200, "temporarily_unavailable"), (400, "server_error"),
                                               (429, "rate_limited")])
    async def test_a_temporary_error_keeps_the_connection(self, env, provider, user, status, error):
        module = make_module(env, {"github": GITHUB})
        row = await _connected(module, provider)
        _age(row, 30)
        _refresh_answer(provider, status=status, body={"error": error})
        with pytest.raises(KirakException) as failed:
            await module.get("github", "/user")
        assert failed.value.code == "INTEGRATION_PROVIDER_UNAVAILABLE"
        assert row["status"] == "active" and row["refresh_lease_until"] == refresh.EPOCH

    async def test_a_success_with_no_token_and_no_error_keeps_the_connection(self, env, provider, user):
        module = make_module(env, {"github": GITHUB})
        row = await _connected(module, provider)
        _age(row, 30)
        _refresh_answer(provider, status=200, body={"token_type": "bearer"})
        with pytest.raises(KirakException) as failed:
            await module.get("github", "/user")
        assert failed.value.code == "INTEGRATION_PROVIDER_ERROR"
        assert row["status"] == "active" and row["refresh_lease_until"] == refresh.EPOCH

    async def test_a_provider_outage_keeps_the_connection_and_retries_later(self, env, provider, user):
        module = make_module(env, {"github": GITHUB})
        row = await _connected(module, provider)
        _age(row, 30)
        _refresh_answer(provider, status=503, body={"error": "down"})
        with pytest.raises(KirakException) as failed:
            await module.get("github", "/user")
        assert failed.value.code == "INTEGRATION_PROVIDER_UNAVAILABLE"
        assert row["status"] == "active" and row["refresh_lease_until"] == refresh.EPOCH
        _refresh_answer(provider, "gho_later")
        provider.answers["/user"] = (200, {})
        await module.get("github", "/user")
        assert store.read_credentials(row)["access_token"] == "gho_later"

    async def test_an_expired_token_with_no_refresh_token_needs_reauth(self, env, provider, user):
        module = make_module(env, {"github": GITHUB})
        row = await _connected(module, provider)
        _seal(row, {"access_token": "gho_old", "token_type": "bearer"})
        _age(row, -10)
        with pytest.raises(KirakException) as refused:
            await module.get("github", "/user")
        assert refused.value.code == "INTEGRATION_NEEDS_REAUTH"
        assert all(r.url.path != "/login/oauth/access_token" for r in provider.calls)

    async def test_concurrent_calls_in_one_process_refresh_once(self, env, provider, user):
        module = make_module(env, {"github": GITHUB})
        row = await _connected(module, provider)
        _age(row, 30)
        _refresh_answer(provider, "gho_new")
        provider.answers["/user"] = (200, {})
        await asyncio.gather(*(module.get("github", "/user") for _ in range(5)))
        token_calls = [r for r in provider.calls if r.url.path == "/login/oauth/access_token"]
        assert len(token_calls) == 1
        assert row["version"] == 2

    async def test_a_refresh_held_by_another_worker_is_waited_for(self, env, provider, user, monkeypatch):
        monkeypatch.setattr(refresh, "WAIT_STEP_SECONDS", 0.02)
        module = make_module(env, {"github": GITHUB})
        row = await _connected(module, provider)
        _age(row, 30)
        row["refresh_lease_until"] = _now() + timedelta(seconds=20)

        async def other_worker_finishes():
            await asyncio.sleep(0.1)
            row["version"] += 1
            row["expires_at"] = _now() + FUTURE
            row["refresh_lease_until"] = refresh.EPOCH
            _seal(row, {"access_token": "gho_other", "token_type": "bearer"})

        provider.answers["/user"] = (200, {})
        asyncio.get_running_loop().create_task(other_worker_finishes())
        response = await module.get("github", "/user")
        assert response.status_code == 200
        assert all(r.url.path != "/login/oauth/access_token" for r in provider.calls)
        assert next(r for r in provider.calls if r.url.path == "/user").headers["authorization"] == "Bearer gho_other"

    async def test_an_expired_lease_is_taken_over(self, env, provider, user):
        module = make_module(env, {"github": GITHUB})
        row = await _connected(module, provider)
        _age(row, 30)
        row["refresh_lease_until"] = _now() - timedelta(seconds=5)  # the worker that held it died
        _refresh_answer(provider, "gho_new")
        provider.answers["/user"] = (200, {})
        await module.get("github", "/user")
        assert len([r for r in provider.calls if r.url.path == "/login/oauth/access_token"]) == 1

    async def test_a_lost_write_marks_the_connection_for_reauthorization(self, env, provider, user, monkeypatch):
        module = make_module(env, {"github": GITHUB})
        row = await _connected(module, provider)
        _age(row, 30)
        _refresh_answer(provider, "gho_new")
        real = store.update_where
        attempts = []

        async def failing(kirak, where, data):
            if "credentials" in data:
                attempts.append(1)
                raise RuntimeError("database went away")
            return await real(kirak, where, data)

        monkeypatch.setattr(store, "update_where", failing)
        with pytest.raises(KirakException) as refused:
            await module.get("github", "/user")
        assert refused.value.code == "INTEGRATION_NEEDS_REAUTH"
        assert len(attempts) == refresh.WRITE_ATTEMPTS
        assert row["status"] == "needs_reauth"

    async def test_reauth_runs_the_after_reauth_needed_hook(self, env, provider, user):
        module = make_module(env, {"github": GITHUB})
        seen = []

        @module.hook("after_reauth_needed")
        async def on_reauth(payload):
            seen.append(payload)

        row = await _connected(module, provider)
        _age(row, 30)
        _refresh_answer(provider, status=400, body={"error": "invalid_grant"})
        with pytest.raises(KirakException):
            await module.get("github", "/user")
        assert seen == [{"integration": "github", "connection_id": row["id"], "user_id": 7,
                         "reason": "invalid_grant"}]


class TestCallOperations:
    async def test_a_proxy_call_returns_status_and_body(self, env, provider, user):
        module = make_module(env, {"github": GITHUB})
        await _connected(module, provider)
        provider.answers["/user"] = (200, {"login": "octo"})
        result = await module.proxy("get", {"integration": "github", "path": "/user", "query": {}, "body": None})
        assert result["data"]["status"] == 200 and result["data"]["body"] == {"login": "octo"}

    async def test_an_answer_over_64_kb_is_refused(self, env, provider, user):
        module = make_module(env, {"github": GITHUB})
        await _connected(module, provider)
        provider.answers["/user"] = (200, {"blob": "x" * (65 * 1024)})
        with pytest.raises(KirakException) as refused:
            await module.proxy("get", {"integration": "github", "path": "/user", "query": {}, "body": None})
        assert refused.value.code == "INTEGRATION_RESPONSE_TOO_LARGE" and refused.value.status_code == 413

    async def test_a_write_sends_its_body_as_json(self, env, provider, user):
        module = make_module(env, {"github": GITHUB})
        await _connected(module, provider)
        provider.answers["/repos/o/r/issues"] = (201, {"number": 1})
        result = await module.proxy("post", {"integration": "github", "path": "/repos/o/r/issues", "query": {},
                                             "body": {"title": "Hi"}})
        assert result["data"]["status"] == 201
        post = next(r for r in provider.calls if r.url.path == "/repos/o/r/issues")
        assert post.method == "POST" and b'"title"' in post.content

    @pytest.mark.parametrize("path", ["../secret", "//evil.example/x", "https://evil.example/", "/a\\b", "user"])
    def test_a_path_that_leaves_the_api_is_refused(self, path):
        with pytest.raises(KirakException) as refused:
            check_path(path)
        assert refused.value.code == "INTEGRATION_PATH_INVALID"

    async def test_check_connection_reports_missing_scopes_and_verifies(self, env, provider, user):
        module = make_module(env, {"github": GITHUB})
        row = await _connected(module, provider)
        row["scopes"] = "read:user"
        provider.answers["/user"] = (200, {})
        ok = await module.check_connection({"integration": "github", "connection_id": row["id"]})
        assert ok["data"]["missing_scopes"] == [] and ok["data"]["verified"] is True
        row["scopes"] = ""
        missing = await module.check_connection({"integration": "github", "connection_id": row["id"]})
        assert missing["data"]["missing_scopes"] == ["read:user"]
        assert missing["data"]["code"] == "INTEGRATION_SCOPE_MISSING"


class TestUnreadableCredentials:
    """Credentials sealed for another row, or a row whose sealed fields were edited, do not decrypt with
    a key that is in the keyring: the row was changed, not the key. The connection must be made again."""

    async def test_credentials_moved_from_another_row_end_the_connection(self, env, provider, user):
        module = make_module(env, {"github": GITHUB})
        row = await _connected(module, provider)
        row["connection_values"] = {"edited": "yes"}  # the sealed AAD no longer matches
        with pytest.raises(KirakException) as refused:
            async with module.client("github") as api:
                await api.get("/user")
        assert refused.value.code == "INTEGRATION_NEEDS_REAUTH" and refused.value.status_code == 409
        assert row["status"] == "needs_reauth" and row["last_error"] == "credentials_unreadable"

    async def test_a_key_missing_from_the_keyring_is_the_operators_error(self, env, provider, user, monkeypatch):
        import base64
        module = make_module(env, {"github": GITHUB})
        row = await _connected(module, provider)
        monkeypatch.setenv("KIRAK_AUTH_ENCRYPTION_KEYS", base64.b64encode(b"C" * 32).decode())
        with pytest.raises(KirakException) as refused:
            async with module.client("github") as api:
                await api.get("/user")
        assert refused.value.code == "ENCRYPTION_KEY_UNKNOWN" and refused.value.status_code == 500
        assert row["status"] == "active"


class TestRefreshTimeout:
    """The refresh POST waits at most 15 seconds (the design), or the instance timeout when shorter."""

    @pytest.mark.parametrize("instance_timeout, expected", [(None, 15.0), (5, 5.0)])
    async def test_the_refresh_timeout(self, env, provider, user, monkeypatch, instance_timeout, expected):
        from kirak.core import http
        seen = []
        real_client = http.client

        def client(**kwargs):
            seen.append(kwargs)
            return real_client(**kwargs)

        monkeypatch.setattr(http, "client", client)
        config = {**GITHUB, **({"timeout": instance_timeout} if instance_timeout else {})}
        module = make_module(env, {"github": config})
        row = await _connected(module, provider)
        _age(row, 30)
        _refresh_answer(provider, "gho_new")
        provider.answers["/user"] = (200, {})
        seen.clear()
        await module.get("github", "/user")
        token_call = next(k for k in seen if "github.com" in k.get("allowed_hosts", [""])[0]
                          and k.get("allowed_hosts") == ["github.com"])
        assert token_call["timeout"] == expected


class TestMissingScopes:
    """A scope granted under another name, implied by a wider one, or never echoed (the offline scope)
    is not missing."""

    @pytest.mark.parametrize("name, config, granted, missing", [
        ("google", {"type": "oauth2", "profile": "google", "client_id": "g"},
         {"openid", "https://www.googleapis.com/auth/userinfo.email"}, []),
        ("google", {"type": "oauth2", "profile": "google", "client_id": "g"}, {"openid"}, ["email"]),
        ("microsoft", {"type": "oauth2", "profile": "microsoft", "client_id": "m", "settings": {"tenant": "common"}},
         {"User.Read"}, []),
        ("shopify", {"type": "oauth2", "profile": "shopify", "client_id": "s"}, {"write_products"}, []),
        ("shopify", {"type": "oauth2", "profile": "shopify", "client_id": "s"}, set(), ["read_products"]),
    ])
    def test_missing_scopes(self, env, monkeypatch, name, config, granted, missing):
        from kirak.integrations.operations.calls import missing_scopes
        monkeypatch.setenv(f"KIRAK_INTEGRATION_{name.upper()}_CLIENT_SECRET", "s")
        provider = make_module(env, {name: config}).instance(name)
        assert missing_scopes(provider, granted) == missing


class TestAppKey:
    async def test_an_app_key_goes_in_the_query_the_profile_names(self, env, provider, monkeypatch):
        monkeypatch.setenv("KIRAK_INTEGRATION_WEATHER_API_KEY", "app-key-1")
        module = make_module(env, {"weather": {"type": "api_key", "base_url": "https://api.weather.example",
                                               "key_owner": "app", "auth": {"in": "query", "name": "appid"}}})
        provider.answers["/onecall"] = (200, {"temp": 11})
        response = await module.get("weather", "/onecall", params={"lat": 1})
        assert response.json() == {"temp": 11}
        sent = next(r for r in provider.calls if r.url.path == "/onecall")
        assert sent.url.params.get("appid") == "app-key-1" and sent.url.params.get("lat") == "1"

    async def test_an_app_key_can_go_in_a_header(self, env, provider, monkeypatch):
        monkeypatch.setenv("KIRAK_INTEGRATION_WEATHER_API_KEY", "app-key-2")
        module = make_module(env, {"weather": {"type": "api_key", "base_url": "https://api.weather.example",
                                               "key_owner": "app", "auth": {"in": "header", "name": "X-Key"}}})
        provider.answers["/onecall"] = (200, {})
        await module.get("weather", "/onecall")
        sent = next(r for r in provider.calls if r.url.path == "/onecall")
        assert sent.headers["x-key"] == "app-key-2"

    @pytest.mark.parametrize("auth, pair", [
        ({"in": "basic"}, b"app-key-3:"),
        ({"in": "basic", "password": "X"}, b"app-key-3:X"),
    ])
    async def test_an_app_key_can_be_the_basic_user_name(self, env, provider, monkeypatch, auth, pair):
        """BambooHR and Freshdesk take the key as the HTTP Basic user name."""
        import base64
        monkeypatch.setenv("KIRAK_INTEGRATION_HR_API_KEY", "app-key-3")
        module = make_module(env, {"hr": {"type": "api_key", "base_url": "https://api.hr.example",
                                          "key_owner": "app", "auth": auth}})
        provider.answers["/employees"] = (200, {})
        await module.get("hr", "/employees")
        sent = next(r for r in provider.calls if r.url.path == "/employees")
        assert sent.headers["authorization"] == "Basic " + base64.b64encode(pair).decode("ascii")
        assert "app-key-3" not in str(sent.url)

    async def test_an_unset_app_key_is_a_configuration_error(self, env, provider, monkeypatch):
        from kirak.core.exceptions import ConfigurationError
        monkeypatch.delenv("KIRAK_INTEGRATION_WEATHER_API_KEY", raising=False)
        module = make_module(env, {"weather": {"type": "api_key", "base_url": "https://api.weather.example",
                                               "key_owner": "app"}})
        with pytest.raises(ConfigurationError):
            await module.get("weather", "/x")

    @pytest.mark.parametrize("role", ["user", "admin"])
    @pytest.mark.parametrize("operation", ["get", "post", "put", "patch", "delete"])
    async def test_the_proxy_refuses_an_app_key(self, env, provider, monkeypatch, role, operation):
        """The proxy lets the caller pick any path, method and body; with the app's key that is the app
        owner's whole account. App code uses client() in its own route instead."""
        monkeypatch.setenv("KIRAK_INTEGRATION_WEATHER_API_KEY", "app-key-3")
        module = make_module(env, {"weather": {"type": "api_key", "base_url": "https://api.weather.example",
                                               "key_owner": "app"}})
        token = set_user_context({"user_id": 7, "role": role})
        try:
            with pytest.raises(KirakException) as refused:
                await module.proxy(operation, {"integration": "weather", "path": "/x", "query": {}, "body": None})
        finally:
            reset_user_context(token)
        assert refused.value.code == "INTEGRATION_PROXY_NOT_ALLOWED" and refused.value.status_code == 403
        assert 'kirak.integrations.client("weather")' in refused.value.message
        assert provider.calls == []

    async def test_a_tool_call_on_an_app_key_still_runs(self, env, provider, user, monkeypatch):
        """Agent and MCP tools reach the operation through dispatch, with their own fixed path and access level."""
        monkeypatch.setenv("KIRAK_INTEGRATION_WEATHER_API_KEY", "app-key-4")
        module = make_module(env, {"weather": {"type": "api_key", "base_url": "https://api.weather.example",
                                               "key_owner": "app"}})
        provider.answers["/forecast"] = (200, {"temp": 12})
        result = await module.dispatch(module.model_name, "get",
                                       {"integration": "weather", "path": "/forecast", "query": {}, "body": None})
        assert result["data"]["body"] == {"temp": 12}


class TestRotationAndAudit:
    async def test_a_row_on_an_old_key_is_resealed_with_the_first_key(self, env, provider, user, monkeypatch):
        import base64
        from kirak.integrations import refresh as refresh_module
        module = make_module(env, {"github": GITHUB})
        row = await _connected(module, provider)
        old_key_id = row["key_id"]
        new_key = base64.b64encode(b"B" * 32).decode()
        monkeypatch.setenv("KIRAK_AUTH_ENCRYPTION_KEYS", f"{new_key},{KEY_OF_TESTS}")
        provider.answers["/user"] = (200, {})
        await module.get("github", "/user")
        assert row["key_id"] == refresh_module.current_key_id() != old_key_id
        assert store.read_credentials(row)["access_token"] == "gho_test"

    async def test_the_call_audit_record_has_the_path_but_no_token(self, env, provider, user, monkeypatch):
        from kirak.monitoring import audit
        records = []
        monkeypatch.setattr(audit, "_integration_call_sink", records.append)
        module = make_module(env, {"github": {**GITHUB, "audit_requests": True}})
        await _connected(module, provider)
        provider.answers["/user/repos"] = (200, [])
        await module.get("github", "/user/repos", params={"secret": "q"})
        assert len(records) == 1
        record = records[0]
        assert record["path"] == "/user/repos" and record["status"] == 200 and record["method"] == "GET"
        assert record["host"] == "api.github.com" and record["connection_id"] is not None
        assert "gho_test" not in str(record) and "secret" not in str(record)

    async def test_the_sample_rate_of_zero_records_nothing(self, env, provider, user, monkeypatch):
        from kirak.monitoring import audit
        records = []
        monkeypatch.setattr(audit, "_integration_call_sink", records.append)
        module = make_module(env, {"github": {**GITHUB, "audit_requests": True, "audit_sample_rate": 0}})
        await _connected(module, provider)
        provider.answers["/user"] = (200, {})
        await module.get("github", "/user")
        assert records == []


class TestKeepAliveRecipe:
    """Kirak has no built-in keep-alive. The recipe in docs/modules/integrations.md: a scheduler
    cron that makes one cheap call on each connection whose refresh token lapses soon. The call refreshes the
    expired access token first, which renews a rolling refresh token. Kept in step with the docs."""

    @staticmethod
    async def keep_integrations_alive(kirak, calls, days_before=7, batch=100):
        # The recipe's body, as the docs show it inside @kirak.scheduler.cron(..., run_as="system").
        cutoff = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=days_before)
        rows = await kirak.fetch("integration_connections", {
            "status": "active",
            "integration__in": list(calls),
            "refresh_expires_at__lt": cutoff,
        }, limit=batch)
        for row in rows["data"]:
            try:
                await kirak.integrations.get(row["integration"], calls[row["integration"]], connection_id=row["id"])
            except KirakException:
                continue

    async def test_only_connections_near_expiry_are_called_and_refreshed(self, env, provider, user):
        from types import SimpleNamespace

        module = make_module(env, {"github": GITHUB})
        row = await _connected(module, provider)
        _age(row, -3600)  # unused for a while: the access token has expired
        row["refresh_expires_at"] = _now() + timedelta(days=2)
        _refresh_answer(provider, "gho_new")
        provider.answers["/user"] = (200, {})
        kirak = SimpleNamespace(fetch=module._kirak.fetch, integrations=module)
        await self.keep_integrations_alive(kirak, {"github": "/user"})
        assert any(r.url.path == "/login/oauth/access_token" for r in provider.calls)
        assert store.read_credentials(row)["access_token"] == "gho_new"

        provider.calls.clear()
        row["refresh_expires_at"] = _now() + timedelta(days=30)
        await self.keep_integrations_alive(kirak, {"github": "/user"})
        assert provider.calls == []

    async def test_a_connection_needing_reauthorization_is_left_alone(self, env, provider, user):
        from types import SimpleNamespace

        module = make_module(env, {"github": GITHUB})
        row = await _connected(module, provider)
        row["refresh_expires_at"] = _now() + timedelta(days=1)
        row["status"] = "needs_reauth"
        kirak = SimpleNamespace(fetch=module._kirak.fetch, integrations=module)
        await self.keep_integrations_alive(kirak, {"github": "/user"})
        assert provider.calls == []

    async def test_a_refused_refresh_does_not_stop_the_others(self, env, provider, user):
        from types import SimpleNamespace

        module = make_module(env, {"github": GITHUB})
        row = await _connected(module, provider)
        _age(row, -3600)
        row["refresh_expires_at"] = _now() + timedelta(days=1)
        _refresh_answer(provider, status=400, body={"error": "invalid_grant"})
        kirak = SimpleNamespace(fetch=module._kirak.fetch, integrations=module)
        await self.keep_integrations_alive(kirak, {"github": "/user"})
        assert row["status"] == "needs_reauth"

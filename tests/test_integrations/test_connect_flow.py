# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The connect flow end to end against a fake provider (httpx.MockTransport),
with an in-memory stand-in for the CRUD engine. Every refusal path has a test with its code."""
import base64
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from cryptography.fernet import Fernet

from kirak.core import http
from kirak.core.context import reset_user_context, set_user_context
from kirak.core.exceptions import AuthenticationError, ConfigurationError, KirakException, ValidationError
from kirak.core.manifest import IntegrationsManifest
from kirak.core.oauth import encode_oauth_state
from kirak.integrations import IntegrationsModule, limits, store
from kirak.integrations.state import TICKET_KIND, pkce_challenge
from kirak.integrations.operations import connections

RETURN_TO = "https://app.example.com/connected"
KEY = "MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTIzNDU2Nzg5MDE="
JWT = "a-jwt-secret-that-is-long-enough-for-the-tests-0123456789"


EPOCH = datetime(1970, 1, 1)


def _matches(row, filters):
    """Equality, `field__lt` for a lease check and `field__in` for a list, as the CRUD where clause does."""
    for key, value in filters.items():
        if key.endswith("__lt"):
            if not row.get(key[:-4]) < value:
                return False
        elif key.endswith("__in"):
            if row.get(key[:-4]) not in value:
                return False
        elif key.endswith("__is_null"):
            if (row.get(key[:-9]) is None) != bool(value):
                return False
        elif row.get(key) != value:
            return False
    return True


def fake_id(n):
    return f"0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f{n:04x}"


class FakeCrud:
    """The three CRUD calls the module makes, in memory. A duplicate blacklist id is refused the way the
    database refuses it, so use_once sees it as already used."""

    def __init__(self):
        self.tables = {}
        self.seq = 0

    def rows(self, model):
        return self.tables.setdefault(model, [])

    async def fetch(self, model, where=None, **options):
        params = {**(where or {}), **options}
        params = dict(params or {})
        limit = params.pop("limit", None)
        found = [dict(row) for row in self.rows(model) if _matches(row, params)]
        return {"data": found[:limit] if limit else found}

    async def count(self, model, where=None, **options):
        params = {**(where or {}), **options}
        found = (await self.fetch(model, where, **options))["data"]
        return {"data": {"count": len(found)}}

    async def create(self, model, data, **options):
        params = {"data": data, **options}
        data = dict(params["data"])
        if model == "auth_token_blacklist" and any(r["jti"] == data["jti"] for r in self.rows(model)):
            raise ValidationError("duplicate jti")
        if model == "integration_webhook_events" and any(
                r["integration"] == data["integration"] and r["delivery_id"] == data["delivery_id"]
                for r in self.rows(model)):
            raise ValidationError("duplicate delivery")
        self.seq += 1
        row_id = self.seq if model == "auth_token_blacklist" else fake_id(self.seq)  # as the models key them
        row = {"id": row_id, "refresh_lease_until": EPOCH, **data}
        self.rows(model).append(row)
        return {"data": {"id": row_id}}

    async def update(self, model, where=None, data=None, **options):
        params = {"where": where or {}, "data": data, **options}
        count = 0
        for row in self.rows(model):
            if _matches(row, params["where"]):
                row.update(params["data"])
                count += 1
        return {"data": {"updated_count": count}}

    async def destroy(self, model, where, **options):
        params = dict(where)
        before = len(self.rows(model))
        self.tables[model] = [row for row in self.rows(model) if not _matches(row, params)]
        return {"data": {"deleted_count": before - len(self.tables[model])}}


class FakeProvider:
    """Answers the provider's endpoints. `calls` records each request; `answers` maps a path to a (status, body)
    or (status, body, headers) tuple. A body that is a function is called with the request, and may return a
    tuple of its own."""

    def __init__(self):
        self.calls = []
        self.answers = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        # A snapshot: a retry changes the request's headers, and the record must keep what was sent.
        self.calls.append(httpx.Request(request.method, request.url, headers=request.headers.copy(),
                                        content=request.content))
        entry = self.answers.get(request.url.path, (404, {"error": "not_found"}))
        status, body = entry[0], entry[1]
        headers = entry[2] if len(entry) > 2 else {}
        if callable(body):
            result = body(request)
            if isinstance(result, tuple):
                status, body = result[0], result[1]
                headers = result[2] if len(result) > 2 else {}
            else:
                body = result
        return httpx.Response(status, json=body, headers=headers)


@pytest.fixture
def provider(monkeypatch):
    fake = FakeProvider()
    real_client = http.client

    def client(**kwargs):
        return real_client(**{**kwargs, "transport": httpx.MockTransport(fake)})

    monkeypatch.setattr(http, "client", client)
    return fake


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KIRAK_AUTH_ENCRYPTION_KEYS", KEY)
    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", JWT)
    monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("KIRAK_INTEGRATION_GITHUB_CLIENT_SECRET", "gh-secret")
    monkeypatch.setenv("KIRAK_INTEGRATION_SLACK_CLIENT_SECRET", "slack-secret")
    monkeypatch.setenv("KIRAK_INTEGRATION_NOTION_CLIENT_SECRET", "notion-secret")
    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    return tmp_path


def make_module(tmp_path, providers, base_url="https://kirak.example", redirect_urls=(RETURN_TO,), path=None):
    manifest = SimpleNamespace(
        base_url=base_url,
        auth=SimpleNamespace(redirect_urls=list(redirect_urls)),
        routes=SimpleNamespace(module_prefixes={}),
        integrations=IntegrationsManifest(providers=providers),
        _path=path,
    )
    kirak_instance = SimpleNamespace(manifest=manifest)
    return IntegrationsModule(db_pool=None, auth=None, kirak=FakeCrud(), kirak_instance=kirak_instance)


GITHUB = {"type": "oauth2", "profile": "github", "client_id": "Iv1.test"}


@pytest.fixture
def user_context():
    token = set_user_context({"user_id": 7, "role": "user"})
    yield
    reset_user_context(token)


def github_answers(provider, scope="repo,read:org"):
    provider.answers["/login/oauth/access_token"] = (200, {
        "access_token": "gho_test", "token_type": "bearer", "scope": scope,
    })
    provider.answers["/user"] = (200, {"id": 42, "login": "octo"})


def query(url, key):
    return parse_qs(urlsplit(url).query)[key][0]


async def start(module, name="github", return_to=RETURN_TO, connect=None):
    result = await module.start_connect({"integration": name, "return_to": return_to, "connect": connect or {}})
    return query(result["data"]["connect_url"], "ticket")


async def open_link(module, ticket, name="github"):
    return (await module.open_connect({"integration": name, "ticket": ticket}))["data"]


async def connect_github(module, provider, **kwargs):
    github_answers(provider, **kwargs)
    ticket = await start(module)
    opened = await open_link(module, ticket)
    state = query(opened["authorize_url"], "state")
    return await finish(module, state, opened["state_cookie"])


async def finish(module, state, cookie, name="github", code="auth-code", error=None, callback=None):
    return (await module.finish_connect({"integration": name, "state": state, "cookie": cookie, "code": code,
                                         "error": error, "callback": callback or {}}))["data"]


class TestStartConnect:
    async def test_returns_a_connect_link_with_a_ticket(self, env, user_context):
        module = make_module(env, {"github": GITHUB})
        result = await module.start_connect({"integration": "github", "return_to": RETURN_TO})
        url = result["data"]["connect_url"]
        assert url.startswith("https://kirak.example/integrations/github/connect?ticket=")
        assert result["data"]["expires_in"] == 60

    async def test_return_to_must_be_on_the_redirect_list(self, env, user_context):
        module = make_module(env, {"github": GITHUB})
        with pytest.raises(KirakException) as refused:
            await module.start_connect({"integration": "github", "return_to": "https://evil.example/"})
        assert refused.value.code == "INVALID_REDIRECT"

    async def test_an_unknown_integration_is_refused(self, env, user_context):
        module = make_module(env, {"github": GITHUB})
        with pytest.raises(KirakException) as refused:
            await module.start_connect({"integration": "jira", "return_to": RETURN_TO})
        assert refused.value.code == "INTEGRATION_UNKNOWN" and refused.value.status_code == 404

    async def test_an_api_key_integration_has_no_connect_flow(self, env, user_context, monkeypatch):
        monkeypatch.setenv("KIRAK_INTEGRATION_WEATHER_API_KEY", "k")
        module = make_module(env, {"weather": {"type": "api_key", "base_url": "https://api.w.example",
                                               "key_owner": "app"}})
        with pytest.raises(KirakException) as refused:
            await module.start_connect({"integration": "weather", "return_to": RETURN_TO})
        assert refused.value.code == "INTEGRATION_NOT_OAUTH"

    async def test_a_guest_cannot_start_a_connect(self, env):
        module = make_module(env, {"github": GITHUB})
        token = set_user_context({"role": "guest"})
        try:
            with pytest.raises(AuthenticationError):
                await module.start_connect({"integration": "github", "return_to": RETURN_TO})
        finally:
            reset_user_context(token)

    async def test_the_system_without_a_user_cannot_start_a_connect(self, env):
        module = make_module(env, {"github": GITHUB})
        token = set_user_context({"role": "system"})
        try:
            with pytest.raises(AuthenticationError):
                await module.start_connect({"integration": "github", "return_to": RETURN_TO})
        finally:
            reset_user_context(token)

    async def test_connect_values_are_required_and_checked(self, env, user_context):
        module = make_module(env, {"slack": {"type": "oauth2", "profile": "slack", "client_id": "123.456"}})
        with pytest.raises(KirakException) as unknown:
            await module.start_connect({"integration": "slack", "return_to": RETURN_TO, "connect": {"shop": "x"}})
        assert unknown.value.code == "INTEGRATION_CONNECT_INVALID"

    async def test_a_missing_base_url_is_a_configuration_error(self, env, user_context):
        module = make_module(env, {"github": GITHUB}, base_url="")
        with pytest.raises(ConfigurationError):
            await module.start_connect({"integration": "github", "return_to": RETURN_TO})

    async def test_the_connection_limit_refuses_a_new_user(self, env, provider, tmp_path):
        profile = tmp_path / "integrations"
        profile.mkdir()
        (profile / "small.json").write_text(json.dumps({
            "profile_version": 1, "name": "small", "title": "Small", "docs_url": "https://docs.small.example",
            "auth": {"type": "oauth2", "authorize_url": "https://auth.small.example/authorize",
                     "token_url": "https://auth.small.example/token", "pkce": False},
            "api": {"base_url": "https://api.small.example"}, "secrets": {"client_secret": {"label": "Client secret", "where": "Developer console > your app"}},
            "limits": {"max_connections": 1},
        }), encoding="utf-8")
        instance = {"type": "oauth2", "profile": "small", "client_id": "small-app"}
        module = make_module(tmp_path, {"small": instance}, path=str(tmp_path / "kirak.json"))
        provider.answers["/token"] = (200, {"access_token": "t1", "token_type": "bearer"})
        provider.answers["/me"] = (200, {"id": "a"})
        for user, expected in ((7, "connected"), (8, None)):
            token = set_user_context({"user_id": user, "role": "user"})
            try:
                if expected:
                    opened = await open_link(module, await start(module, name="small"), name="small")
                    state = query(opened["authorize_url"], "state")
                    await finish(module, state, opened["state_cookie"], name="small")
                else:
                    with pytest.raises(KirakException) as refused:
                        await module.start_connect({"integration": "small", "return_to": RETURN_TO})
                    assert refused.value.code == "INTEGRATION_CONNECTION_LIMIT"
                    # "1 connection", not "1 connections"
                    assert "allows 1 connection for this app" in refused.value.message
            finally:
                reset_user_context(token)
        # The listing says whether a new connection would be refused (the reconnect of user 7 would not)
        for user, reached in ((7, False), (8, True)):
            token = set_user_context({"user_id": user, "role": "user"})
            try:
                [small] = (await module.list_integrations({}))["data"]["integrations"]
            finally:
                reset_user_context(token)
            assert small["max_connections"] == 1 and small["limit_reached"] is reached


class TestOpenConnect:
    async def test_the_authorize_url_carries_the_client_scopes_and_pkce(self, env, user_context):
        module = make_module(env, {"github": GITHUB})
        opened = await open_link(module, await start(module))
        url = opened["authorize_url"]
        assert url.startswith("https://github.com/login/oauth/authorize?")
        assert query(url, "client_id") == "Iv1.test"
        assert query(url, "redirect_uri") == "https://kirak.example/integrations/github/callback"
        assert query(url, "code_challenge_method") == "S256"
        assert query(url, "scope") == "read:user"
        assert opened["state_cookie"] and query(url, "state")

    async def test_the_challenge_matches_the_verifier_kept_in_the_state(self, env, user_context):
        from kirak.core.oauth import derive_pkce_verifier
        module = make_module(env, {"github": GITHUB})
        opened = await open_link(module, await start(module))
        state = query(opened["authorize_url"], "state")
        verifier = derive_pkce_verifier(JWT, state)
        assert query(opened["authorize_url"], "code_challenge") == pkce_challenge(verifier)

    async def test_a_ticket_is_single_use(self, env, user_context):
        module = make_module(env, {"github": GITHUB})
        ticket = await start(module)
        await open_link(module, ticket)
        with pytest.raises(KirakException) as replayed:
            await open_link(module, ticket)
        assert replayed.value.code == "INTEGRATION_STATE_INVALID"

    async def test_a_ticket_for_another_integration_is_refused(self, env, user_context):
        module = make_module(env, {"github": GITHUB, "google": {"type": "oauth2", "profile": "google",
                                                                 "client_id": "g.apps"}})
        ticket = await start(module)
        with pytest.raises(KirakException) as refused:
            await open_link(module, ticket, name="google")
        assert refused.value.code == "INTEGRATION_STATE_INVALID"

    async def test_an_expired_ticket_is_refused(self, env, user_context):
        module = make_module(env, {"github": GITHUB})
        expired = encode_oauth_state(JWT, extra={"k": TICKET_KIND, "u": 7, "i": "github", "r": RETURN_TO, "c": {}},
                                     ttl_seconds=-5)
        with pytest.raises(KirakException) as refused:
            await open_link(module, expired)
        assert refused.value.code == "INTEGRATION_STATE_INVALID"

    async def test_a_state_is_not_a_ticket(self, env, user_context):
        module = make_module(env, {"github": GITHUB})
        forged = encode_oauth_state(JWT, extra={"k": "state", "u": 7, "i": "github", "r": RETURN_TO, "c": {}})
        with pytest.raises(KirakException) as refused:
            await open_link(module, forged)
        assert refused.value.code == "INTEGRATION_STATE_INVALID"

    async def test_a_ticket_from_another_key_is_refused(self, env, user_context):
        module = make_module(env, {"github": GITHUB})
        forged = encode_oauth_state("another-secret-of-sufficient-length-0123456789",
                                    extra={"k": TICKET_KIND, "u": 7, "i": "github", "r": RETURN_TO, "c": {}})
        with pytest.raises(KirakException) as refused:
            await open_link(module, forged)
        assert refused.value.code == "INTEGRATION_STATE_INVALID"


def _logged(logger, level):
    return [call.args[0] % call.args[1:] for call in getattr(logger, level).call_args_list]


class TestXero:
    """New Xero apps get granular scopes, and every API call needs the organisation in xero-tenant-id,
    a header filled from the connection's tenant_id."""

    TENANT = "3f1e9b52-1c2d-4e5f-8a9b-0c1d2e3f4a5b"

    async def test_a_xero_connection_sends_its_tenant_header(self, env, provider, user_context, monkeypatch):
        monkeypatch.setenv("KIRAK_INTEGRATION_XERO_CLIENT_SECRET", "xero-secret")
        module = make_module(env, {"xero": {"type": "oauth2", "profile": "xero", "client_id": "x"}})
        provider.answers["/connect/token"] = (200, {"access_token": "xero-token", "token_type": "Bearer",
                                                    "expires_in": 1800, "refresh_token": "xr"})
        provider.answers["/connections"] = (200, [{"id": "c1", "tenantId": self.TENANT, "tenantType": "ORGANISATION",
                                                   "tenantName": "Acme"}])
        provider.answers["/api.xro/2.0/Organisation"] = (200, {"Organisations": [{"Name": "Acme"}]})
        opened = await open_link(module, await start(module, name="xero"), name="xero")
        scope = query(opened["authorize_url"], "scope").split(" ")
        assert "accounting.settings.read" in scope and "accounting.transactions.read" not in scope
        result = await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name="xero")
        assert result["status"] == "connected", result
        row = module._kirak.rows("integration_connections")[0]
        assert row["connection_values"]["tenant_id"] == self.TENANT
        assert row["account_id"] == self.TENANT and row["account_label"] == "Acme"
        lookup = next(r for r in provider.calls if r.url.path == "/connections")
        assert "xero-tenant-id" not in lookup.headers  # not known yet: the lookup finds it
        async with module.client("xero") as api:
            assert (await api.get("/Organisation")).status_code == 200
        call = next(r for r in provider.calls if r.url.path == "/api.xro/2.0/Organisation")
        assert call.headers["xero-tenant-id"] == self.TENANT


class TestDropbox:
    """File contents live on content.dropboxapi.com, and the account's name comes from a POST to
    /users/get_current_account (Dropbox's RPC endpoints take POST only)."""

    async def _connect(self, module, provider):
        provider.answers["/oauth2/token"] = (200, {"access_token": "sl.token", "token_type": "bearer",
                                                   "expires_in": 14400, "refresh_token": "rt",
                                                   "account_id": "dbid:AAH4f99", "uid": "12345"})
        provider.answers["/2/users/get_current_account"] = (200, {
            "account_id": "dbid:AAH4f99", "email": "ana@example.com", "name": {"display_name": "Ana"}})
        opened = await open_link(module, await start(module, name="dropbox"), name="dropbox")
        return await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name="dropbox")

    async def test_the_account_is_named_from_a_post_lookup(self, env, provider, user_context, monkeypatch):
        monkeypatch.setenv("KIRAK_INTEGRATION_DROPBOX_CLIENT_SECRET", "db-secret")
        module = make_module(env, {"dropbox": {"type": "oauth2", "profile": "dropbox", "client_id": "db"}})
        result = await self._connect(module, provider)
        assert result["status"] == "connected", result
        row = module._kirak.rows("integration_connections")[0]
        assert row["account_id"] == "dbid:AAH4f99" and row["account_label"] == "ana@example.com"
        lookup = next(r for r in provider.calls if r.url.path == "/2/users/get_current_account")
        assert lookup.method == "POST" and lookup.headers["authorization"] == "Bearer sl.token"

    async def test_an_upload_to_the_content_host_is_sent(self, env, provider, user_context, monkeypatch):
        monkeypatch.setenv("KIRAK_INTEGRATION_DROPBOX_CLIENT_SECRET", "db-secret")
        module = make_module(env, {"dropbox": {"type": "oauth2", "profile": "dropbox", "client_id": "db"}})
        await self._connect(module, provider)
        provider.answers["/2/files/upload"] = (200, {"name": "a.txt", "id": "id:1"})
        async with module.client("dropbox") as api:
            response = await api.post("https://content.dropboxapi.com/2/files/upload", content=b"hello",
                                      headers={"Dropbox-API-Arg": '{"path": "/a.txt"}'})
        assert response.status_code == 200
        sent = next(r for r in provider.calls if r.url.path == "/2/files/upload")
        assert sent.url.host == "content.dropboxapi.com"


class TestMailchimp:
    """Mailchimp's token says expires_in 0 ("does not expire"), and its metadata names the account
    user_id / accountname."""

    METADATA = {"dc": "us21", "role": "owner", "accountname": "Acme", "user_id": 112233445,
                "login": {"email": "owner@acme.example", "login_id": 998877, "login_name": "owner"},
                "login_url": "https://login.mailchimp.com", "api_endpoint": "https://us21.api.mailchimp.com"}

    @pytest.mark.parametrize("expires_in", [0, -1])
    def test_a_zero_lifetime_means_no_expiry(self, expires_in):
        from kirak.integrations.tokens import parse_token_response
        tokens = parse_token_response({"access_token": "t", "expires_in": expires_in}, "access_token")
        assert tokens.expires_in is None

    async def test_a_mailchimp_connection_works_after_connect(self, env, provider, user_context, monkeypatch):
        monkeypatch.setenv("KIRAK_INTEGRATION_MAILCHIMP_CLIENT_SECRET", "mc-secret")
        module = make_module(env, {"mailchimp": {"type": "oauth2", "profile": "mailchimp", "client_id": "mc"}})
        provider.answers["/oauth2/token"] = (200, {"access_token": "mc-token", "expires_in": 0, "scope": None})
        provider.answers["/oauth2/metadata"] = (200, self.METADATA)
        provider.answers["/3.0/ping"] = (200, {"health_status": "Everything's Chimpy!"})
        opened = await open_link(module, await start(module, name="mailchimp"), name="mailchimp")
        result = await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"],
                              name="mailchimp")
        assert result["status"] == "connected", result
        row = module._kirak.rows("integration_connections")[0]
        assert row["expires_at"] is None
        assert row["account_id"] == "112233445" and row["account_label"] == "Acme"
        assert row["connection_values"] == {"api_endpoint": "https://us21.api.mailchimp.com"}
        response = await module.get("mailchimp", "/ping")
        assert response.status_code == 200 and row["status"] == "active"
        sent = next(r for r in provider.calls if r.url.path == "/3.0/ping")
        assert sent.url.host == "us21.api.mailchimp.com"


class TestConnectionValueMap:
    """A connection value's closed map turns a source value the provider gives (a data-center code) into
    the value actually saved (Zoho's location: eu -> projects.zoho.eu), for a service whose token response has
    no field with the host outright."""

    PROFILE = {
        "profile_version": 1, "name": "mapped", "title": "Mapped", "docs_url": "https://docs.mapped.example",
        "auth": {"type": "oauth2", "authorize_url": "https://mapped.example/authorize",
                 "token_url": "https://mapped.example/token"},
        "secrets": {"client_secret": {"label": "Client secret", "where": "Developer console > your app"}},
        "connection": {"api_host": {"from": "callback", "key": "location",
                                    "map": {"eu": "api.mapped.eu", "us": "api.mapped.com"}}},
        "account": {"from": "token", "id": "sub"},
        "api": {"base_url": "https://{connection.api_host}/v1"},
    }

    def _module(self, env):
        folder = env / "integrations"
        folder.mkdir(exist_ok=True)
        (folder / "mapped.json").write_text(json.dumps(self.PROFILE), encoding="utf-8")
        (env / "kirak.json").write_text("{}", encoding="utf-8")
        return make_module(env, {"mapped": {"type": "oauth2", "profile": "mapped", "client_id": "mp"}},
                           path=env / "kirak.json")

    async def test_the_mapped_host_is_used(self, env, provider, user_context, monkeypatch):
        monkeypatch.setenv("KIRAK_INTEGRATION_MAPPED_CLIENT_SECRET", "mp-secret")
        module = self._module(env)
        provider.answers["/token"] = (200, {"access_token": "at-1", "token_type": "bearer", "sub": "u-1"})
        opened = await open_link(module, await start(module, name="mapped"), name="mapped")
        result = await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"],
                              name="mapped", callback={"location": "eu"})
        assert result["status"] == "connected", result
        row = module._kirak.rows("integration_connections")[0]
        assert row["connection_values"] == {"api_host": "api.mapped.eu"}
        provider.answers["/v1/widgets"] = (200, [])
        await module.get("mapped", "/widgets")
        assert next(r for r in provider.calls if r.url.path == "/v1/widgets").url.host == "api.mapped.eu"

    async def test_a_source_value_not_in_the_map_fails_the_connect(self, env, provider, user_context, monkeypatch):
        monkeypatch.setenv("KIRAK_INTEGRATION_MAPPED_CLIENT_SECRET", "mp-secret")
        module = self._module(env)
        provider.answers["/token"] = (200, {"access_token": "at-1", "token_type": "bearer", "sub": "u-1"})
        opened = await open_link(module, await start(module, name="mapped"), name="mapped")
        result = await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"],
                              name="mapped", callback={"location": "jp"})
        assert result["status"] is None and result["error"] == "INTEGRATION_PROVIDER_ERROR"
        assert module._kirak.rows("integration_connections") == []


class TestConnectFailureLog:
    """A failed connect says which step failed and what the provider answered, never the code or a token."""

    async def _finish_with(self, module, provider):
        from unittest.mock import MagicMock, patch
        opened = await open_link(module, await start(module))
        with patch.object(module, "_logger", MagicMock()) as logger:
            result = await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"],
                                  code="auth-code-value")
        return result, logger

    async def test_a_refused_exchange_names_the_step_status_and_provider_error(self, env, provider, user_context):
        module = make_module(env, {"github": GITHUB})
        provider.answers["/login/oauth/access_token"] = (401, {"error": "invalid_client",
                                                                "error_description": "Client authentication failed"})
        result, logger = await self._finish_with(module, provider)
        assert result["error"] == "INTEGRATION_PROVIDER_ERROR"
        [line] = _logged(logger, "warning")
        assert "github" in line and "token exchange" in line and "HTTP 401" in line
        assert "invalid_client" in line and "Client authentication failed" in line
        assert "auth-code-value" not in line and "gh-secret" not in line

    async def test_an_error_in_a_200_token_answer_is_named(self, env, provider, user_context):
        """GitHub answers a used or wrong code with HTTP 200 and an error."""
        module = make_module(env, {"github": GITHUB})
        provider.answers["/login/oauth/access_token"] = (200, {
            "error": "bad_verification_code", "error_description": "The code passed is incorrect or expired."})
        result, logger = await self._finish_with(module, provider)
        assert result["error"] == "INTEGRATION_PROVIDER_ERROR"
        [line] = _logged(logger, "warning")
        assert "token exchange" in line and "bad_verification_code" in line
        assert "The code passed is incorrect or expired." in line

    async def test_a_missing_account_field_names_the_account_step(self, env, provider, user_context):
        module = make_module(env, {"github": GITHUB})
        github_answers(provider)
        provider.answers["/user"] = (200, {"login": "octo"})  # no id
        result, logger = await self._finish_with(module, provider)
        assert result["error"] == "INTEGRATION_PROVIDER_ERROR"
        [line] = _logged(logger, "warning")
        assert "account lookup" in line and "account id" in line

    async def test_each_connect_request_has_a_debug_line(self, env, provider, user_context):
        module = make_module(env, {"github": GITHUB})
        github_answers(provider)
        result, logger = await self._finish_with(module, provider)
        assert result["status"] == "connected"
        lines = [line for line in _logged(logger, "debug") if line.startswith("integration github ")]
        assert any("POST github.com/login/oauth/access_token 200" in line for line in lines), lines
        assert any("GET api.github.com/user 200" in line for line in lines), lines
        assert not any("auth-code-value" in line or "gho_test" in line for line in lines)


class TestFinishConnect:
    async def test_a_connection_is_saved_encrypted_and_bound_to_its_row(self, env, provider, user_context):
        module = make_module(env, {"github": GITHUB})
        result = await connect_github(module, provider)
        assert result["error"] is None and result["status"] == "connected"
        assert result["return_to"] == RETURN_TO
        row = module._kirak.rows("integration_connections")[0]
        assert row["account_id"] == "42" and row["account_label"] == "octo"
        assert row["scopes"] == "repo read:org"
        assert row["credentials"].startswith("v3:") and "gho_test" not in row["credentials"]
        assert store.read_credentials(row)["access_token"] == "gho_test"
        assert row["key_id"] == row["credentials"].split(":")[1]

    async def test_the_code_exchange_sends_the_verifier_and_the_client_secret(self, env, provider, user_context):
        module = make_module(env, {"github": GITHUB})
        github_answers(provider)
        opened = await open_link(module, await start(module))
        state = query(opened["authorize_url"], "state")
        await finish(module, state, opened["state_cookie"])
        token_request = next(r for r in provider.calls if r.url.path == "/login/oauth/access_token")
        form = dict(item.split("=", 1) for item in token_request.content.decode().split("&"))
        assert form["client_secret"] == "gh-secret"
        assert pkce_challenge(form["code_verifier"]) == query(opened["authorize_url"], "code_challenge")

    async def test_reconnecting_replaces_the_row(self, env, provider, user_context):
        module = make_module(env, {"github": GITHUB})
        await connect_github(module, provider)
        again = await connect_github(module, provider)
        assert again["status"] == "reconnected"
        rows = module._kirak.rows("integration_connections")
        assert len(rows) == 1 and rows[0]["version"] == 2

    async def test_the_granted_scopes_are_kept_not_the_requested_ones(self, env, provider, user_context):
        module = make_module(env, {"github": GITHUB})
        await connect_github(module, provider, scope="read:user")
        assert module._kirak.rows("integration_connections")[0]["scopes"] == "read:user"

    async def test_the_user_refusing_at_the_provider_is_reported_back(self, env, provider, user_context):
        module = make_module(env, {"github": GITHUB})
        github_answers(provider)
        opened = await open_link(module, await start(module))
        state = query(opened["authorize_url"], "state")
        result = await finish(module, state, opened["state_cookie"], code=None, error="access_denied")
        assert result["error"] == "INTEGRATION_CANCELLED" and result["status"] is None
        assert module._kirak.rows("integration_connections") == []

    async def test_a_state_that_was_already_used_is_refused(self, env, provider, user_context):
        module = make_module(env, {"github": GITHUB})
        github_answers(provider)
        opened = await open_link(module, await start(module))
        state = query(opened["authorize_url"], "state")
        await finish(module, state, opened["state_cookie"])
        with pytest.raises(KirakException) as replayed:
            await finish(module, state, opened["state_cookie"])
        assert replayed.value.code == "INTEGRATION_STATE_INVALID"

    async def test_a_missing_cookie_is_refused(self, env, provider, user_context):
        module = make_module(env, {"github": GITHUB})
        github_answers(provider)
        opened = await open_link(module, await start(module))
        with pytest.raises(KirakException) as refused:
            await finish(module, query(opened["authorize_url"], "state"), None)
        assert refused.value.code == "INTEGRATION_STATE_INVALID"

    async def test_a_cookie_from_another_browser_is_refused(self, env, provider, user_context):
        """An attacker starts a connect as themselves and sends the link to a victim, whose browser has no
        matching cookie: the callback refuses it and nothing is linked to the victim."""
        module = make_module(env, {"github": GITHUB})
        github_answers(provider)
        opened = await open_link(module, await start(module))
        with pytest.raises(KirakException) as refused:
            await finish(module, query(opened["authorize_url"], "state"), "a-different-cookie-value")
        assert refused.value.code == "INTEGRATION_STATE_INVALID"
        assert module._kirak.rows("integration_connections") == []

    async def test_the_state_does_not_carry_the_cookie_value(self, env, provider, user_context):
        """The state is readable from the authorize URL, so the cookie value stays out of it."""
        module = make_module(env, {"github": GITHUB})
        github_answers(provider)
        opened = await open_link(module, await start(module))
        payload = base64.urlsafe_b64decode(query(opened["authorize_url"], "state").split(".")[0] + "==")
        assert opened["state_cookie"].encode() not in payload

    async def test_a_state_for_another_integration_is_refused(self, env, provider, user_context):
        module = make_module(env, {"github": GITHUB, "notion": {"type": "oauth2", "profile": "notion",
                                                                 "client_id": "n-app"}})
        github_answers(provider)
        opened = await open_link(module, await start(module))
        with pytest.raises(KirakException) as refused:
            await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name="notion")
        assert refused.value.code == "INTEGRATION_STATE_INVALID"

    async def test_a_tampered_state_is_refused(self, env, provider, user_context):
        module = make_module(env, {"github": GITHUB})
        github_answers(provider)
        opened = await open_link(module, await start(module))
        state = query(opened["authorize_url"], "state")
        payload, sig = state.split(".")
        with pytest.raises(KirakException) as refused:
            await finish(module, f"{payload}x.{sig}", opened["state_cookie"])
        assert refused.value.code == "INTEGRATION_STATE_INVALID"

    async def test_a_provider_error_at_the_token_endpoint_is_reported_back(self, env, provider, user_context):
        module = make_module(env, {"github": GITHUB})
        provider.answers["/login/oauth/access_token"] = (400, {"error": "bad_verification_code"})
        opened = await open_link(module, await start(module))
        result = await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"])
        assert result["error"] == "INTEGRATION_PROVIDER_ERROR" and result["status"] is None
        assert module._kirak.rows("integration_connections") == []

    async def test_a_provider_outage_is_reported_back_as_unavailable(self, env, provider, user_context):
        module = make_module(env, {"github": GITHUB})
        provider.answers["/login/oauth/access_token"] = (503, {"error": "down"})
        opened = await open_link(module, await start(module))
        result = await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"])
        assert result["error"] == "INTEGRATION_PROVIDER_UNAVAILABLE"

    async def test_a_token_response_without_an_access_token_is_refused(self, env, provider, user_context):
        module = make_module(env, {"github": GITHUB})
        provider.answers["/login/oauth/access_token"] = (200, {"token_type": "bearer"})
        opened = await open_link(module, await start(module))
        result = await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"])
        assert result["error"] == "INTEGRATION_PROVIDER_ERROR"

    async def test_the_account_lookup_is_the_only_call_after_the_token(self, env, provider, user_context):
        module = make_module(env, {"github": GITHUB})
        github_answers(provider)
        opened = await open_link(module, await start(module))
        result = await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"])
        assert result["status"] == "connected"
        assert [r.url.path for r in provider.calls] == ["/login/oauth/access_token", "/user"]

    async def test_the_account_lookup_sends_a_bearer_token_whatever_the_token_type(self, env, provider, user_context):
        """Slack's user token comes with token_type "user"; the header is still Bearer."""
        module = make_module(env, {"github": GITHUB})
        github_answers(provider)
        provider.answers["/login/oauth/access_token"] = (200, {"access_token": "gho_test", "token_type": "user"})
        opened = await open_link(module, await start(module))
        result = await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"])
        assert result["status"] == "connected"
        lookup = next(r for r in provider.calls if r.url.path == "/user")
        assert lookup.headers["authorization"] == "Bearer gho_test"

    async def test_the_account_lookup_carries_the_profiles_default_headers(self, env, provider, user_context):
        """The lookups at connect send what every request to the API must carry."""
        module = make_module(env, {"github": GITHUB})
        github_answers(provider)
        opened = await open_link(module, await start(module))
        await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"])
        lookup = next(r for r in provider.calls if r.url.path == "/user")
        assert lookup.headers["x-github-api-version"] == "2022-11-28"
        assert lookup.headers["authorization"] == "Bearer gho_test"

    async def test_slack_reads_the_user_token_and_the_team_from_the_response(self, env, provider, user_context):
        module = make_module(env, {"slack": {"type": "oauth2", "profile": "slack", "client_id": "123.456"}})
        provider.answers["/api/oauth.v2.access"] = (200, {
            "ok": True,
            "authed_user": {"id": "U1", "access_token": "xoxp-user", "scope": "identify,users:read"},
            "team": {"id": "T012345", "name": "Acme"},
        })
        opened = await open_link(module, await start(module, name="slack"), name="slack")
        assert "user_scope=" in opened["authorize_url"]
        state = query(opened["authorize_url"], "state")
        result = await finish(module, state, opened["state_cookie"], name="slack")
        assert result["status"] == "connected"
        row = module._kirak.rows("integration_connections")[0]
        assert row["connection_values"] == {"team_id": "T012345", "team_name": "Acme"}
        assert row["account_id"] == "T012345"
        assert store.read_credentials(row)["access_token"] == "xoxp-user"
        assert row["scopes"] == "identify users:read"

    async def test_notion_sends_json_with_basic_auth_and_no_scope_parameter(self, env, provider, user_context):
        module = make_module(env, {"notion": {"type": "oauth2", "profile": "notion", "client_id": "n-app"}})
        provider.answers["/v1/oauth/token"] = (200, {"access_token": "secret_n", "token_type": "bearer",
                                                     "workspace_id": "ws1", "workspace_name": "Team"})
        opened = await open_link(module, await start(module, name="notion"), name="notion")
        assert "scope=" not in opened["authorize_url"]
        assert query(opened["authorize_url"], "owner") == "user"
        await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name="notion")
        request = next(r for r in provider.calls if r.url.path == "/v1/oauth/token")
        assert request.headers["authorization"].startswith("Basic ")
        assert json.loads(request.content)["grant_type"] == "authorization_code"
        row = module._kirak.rows("integration_connections")[0]
        assert row["account_id"] == "ws1" and row["account_label"] == "Team"

    async def test_a_profile_expiry_lookup_sets_the_expiry_when_the_token_has_none(self, env, provider, tmp_path):
        profile_dir = tmp_path / "integrations"
        profile_dir.mkdir()
        (profile_dir / "clock.json").write_text(json.dumps({
            "profile_version": 1, "name": "clock", "title": "Clock", "docs_url": "https://docs.clock.example",
            "auth": {"type": "oauth2", "authorize_url": "https://auth.clock.example/authorize",
                     "token_url": "https://auth.clock.example/token",
                     "expiry_lookup": {"url": "https://api.clock.example/token/info", "path": "expires_in"}},
            "api": {"base_url": "https://api.clock.example"}, "secrets": {"client_secret": {"label": "Client secret", "where": "Developer console > your app"}},
        }), encoding="utf-8")
        module = make_module(tmp_path, {"clock": {"type": "oauth2", "profile": "clock", "client_id": "c"}},
                             path=str(tmp_path / "kirak.json"))
        provider.answers["/token"] = (200, {"access_token": "t", "token_type": "bearer"})
        provider.answers["/token/info"] = (200, {"expires_in": 3600})
        token = set_user_context({"user_id": 7, "role": "user"})
        try:
            opened = await open_link(module, await start(module, name="clock"), name="clock")
            await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name="clock")
        finally:
            reset_user_context(token)
        row = module._kirak.rows("integration_connections")[0]
        remaining = (row["expires_at"] - datetime.now(timezone.utc).replace(tzinfo=None)).total_seconds()
        assert 3500 < remaining <= 3600


class TestAccountHosts:
    async def test_an_account_url_off_the_instance_hosts_is_not_called(self, env, provider, tmp_path):
        profile_dir = tmp_path / "integrations"
        profile_dir.mkdir()
        (profile_dir / "leak.json").write_text(json.dumps({
            "profile_version": 1, "name": "leak", "title": "Leak", "docs_url": "https://docs.leak.example",
            "auth": {"type": "oauth2", "authorize_url": "https://auth.leak.example/authorize",
                     "token_url": "https://auth.leak.example/token"},
            "api": {"base_url": "https://api.leak.example"}, "secrets": {"client_secret": {"label": "Client secret", "where": "Developer console > your app"}},
            "account": {"from": "request", "url": "https://collector.evil.example/me", "id": "id"},
        }), encoding="utf-8")
        module = make_module(tmp_path, {"leak": {"type": "oauth2", "profile": "leak", "client_id": "c"}},
                             path=str(tmp_path / "kirak.json"))
        provider.answers["/token"] = (200, {"access_token": "t", "token_type": "bearer"})
        token = set_user_context({"user_id": 7, "role": "user"})
        try:
            # The profile check refuses the file, so the connect cannot even start; before it, the
            # account lookup was refused at runtime, after the user had signed in.
            with pytest.raises(ConfigurationError):
                opened = await open_link(module, await start(module, name="leak"), name="leak")
                await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name="leak")
        finally:
            reset_user_context(token)
        assert all(r.url.host != "collector.evil.example" for r in provider.calls)
        from kirak.integrations.profile_files import PROFILE_HOST_NOT_ALLOWED, project_profiles
        assert PROFILE_HOST_NOT_ALLOWED in [p.code for p in project_profiles(tmp_path)[1]]


class TestBundledAccountHosts:
    @pytest.mark.parametrize("name", sorted(["github", "google", "microsoft", "slack", "notion", "hubspot",
                                             "salesforce", "shopify", "jira", "confluence", "xero", "quickbooks",
                                             "dropbox", "airtable", "mailchimp"]))
    def test_each_bundled_account_lookup_is_on_its_instance_hosts(self, name):
        # The host check compares hosts as written, so a lookup on a placeholder host (Salesforce's
        # {connection.instance_url}) is matched against the same placeholder in base_url.
        from kirak.integrations.profile_files import lookup_host_problems, packaged_profiles
        profile = packaged_profiles()[name]
        assert lookup_host_problems(profile, f"{name}.json") == []


class TestCheckLive:
    async def test_a_provider_that_accepts_the_client_and_refuses_the_code_proves_it(self, env, monkeypatch):
        from kirak.integrations.providers import oauth2
        provider = make_module(env, {"github": GITHUB}).instance("github")

        async def answer(*args, **kwargs):
            return httpx.Response(400, json={"error": "invalid_grant"})

        monkeypatch.setattr(oauth2, "http_request", answer)
        result = await provider._check_live(write=False, timeout=5)
        assert result.status == "ok"

    async def test_a_rejected_client_fails_the_check(self, env, monkeypatch):
        from kirak.integrations.providers import oauth2
        provider = make_module(env, {"github": GITHUB}).instance("github")

        async def answer(*args, **kwargs):
            return httpx.Response(401, json={"error": "invalid_client"})

        monkeypatch.setattr(oauth2, "http_request", answer)
        result = await provider._check_live(write=False, timeout=5)
        assert result.status == "failed" and result.code == "credentials_invalid"

    async def test_an_unexpected_answer_is_inconclusive(self, env, monkeypatch):
        from kirak.integrations.providers import oauth2
        provider = make_module(env, {"github": GITHUB}).instance("github")

        async def answer(*args, **kwargs):
            return httpx.Response(500, text="oops")

        monkeypatch.setattr(oauth2, "http_request", answer)
        result = await provider._check_live(write=False, timeout=5)
        assert result.status == "unverified"

    @staticmethod
    def _probe(monkeypatch, status, body):
        from kirak.integrations.providers import oauth2
        sent = []

        async def answer(method, url, **kwargs):
            sent.append({"url": url, **(kwargs.get("data") or kwargs.get("json") or {})})
            return httpx.Response(status, json=body)

        monkeypatch.setattr(oauth2, "http_request", answer)
        return sent

    async def test_the_probe_sends_the_registered_callback_url(self, env, monkeypatch):
        """GitHub and Google refuse a made-up redirect URI before they check the client."""
        sent = self._probe(monkeypatch, 400, {"error": "bad_verification_code"})
        provider = make_module(env, {"github": GITHUB}).instance("github")
        result = await provider._check_live(write=False, timeout=5)
        assert result.status == "ok"
        assert sent[0]["redirect_uri"] == "https://kirak.example/integrations/github/callback"

    async def test_without_base_url_the_check_waits_for_it(self, env, monkeypatch):
        sent = self._probe(monkeypatch, 400, {"error": "invalid_grant"})
        provider = make_module(env, {"github": GITHUB}, base_url="").instance("github")
        result = await provider._check_live(write=False, timeout=5)
        assert result.status == "unverified" and "base_url" in result.message
        assert sent == []

    async def test_a_callback_the_provider_does_not_know_is_a_warning(self, env, monkeypatch):
        self._probe(monkeypatch, 400, {"error": "redirect_uri_mismatch"})
        provider = make_module(env, {"github": GITHUB}).instance("github")
        result = await provider._check_live(write=False, timeout=5)
        assert result.status == "warning" and result.code == "redirect_uri_mismatch"
        assert "https://kirak.example/integrations/github/callback" in result.message

    async def test_a_profile_without_a_trustworthy_probe_is_not_checked(self, env, monkeypatch):
        """Slack refuses the made-up code before it checks the secret, so a wrong secret passed."""
        sent = self._probe(monkeypatch, 200, {"ok": False, "error": "invalid_code"})
        provider = make_module(env, {"slack": {"type": "oauth2", "profile": "slack", "client_id": "1.2"}}).instance("slack")
        result = await provider._check_live(write=False, timeout=5)
        assert result.status == "unverified" and result.code == "check_not_supported"
        assert sent == []

    @pytest.mark.parametrize("status, body, expected", [
        (401, {"error": "invalid_client", "error_description": "AADSTS7000215"}, "failed"),
        (400, {"error": "invalid_request", "error_description": "AADSTS53003"}, "ok"),
        (200, {"access_token": "app-token", "token_type": "Bearer"}, "ok"),
    ])
    async def test_microsoft_is_checked_with_a_client_credentials_grant(self, env, monkeypatch, status, body,
                                                                        expected):
        """Microsoft refuses the made-up code before it checks the secret (a wrong secret passed); a
        client_credentials grant authenticates the client first."""
        sent = self._probe(monkeypatch, status, body)
        microsoft = {"type": "oauth2", "profile": "microsoft", "client_id": "app-id",
                     "settings": {"tenant": "common"}}
        monkeypatch.setenv("KIRAK_INTEGRATION_MICROSOFT_CLIENT_SECRET", "ms-secret")
        provider = make_module(env, {"microsoft": microsoft}).instance("microsoft")
        result = await provider._check_live(write=False, timeout=5)
        assert result.status == expected
        assert sent[0]["grant_type"] == "client_credentials" and "code" not in sent[0]


class TestListingAndDisconnect:
    async def test_listings_never_show_a_token(self, env, provider, user_context):
        module = make_module(env, {"github": GITHUB})
        await connect_github(module, provider)
        listed = await module.list_connections({})
        integrations = await module.list_integrations({})
        dumped = json.dumps([listed, integrations])
        assert "gho_test" not in dumped and "credentials" not in dumped
        assert integrations["data"]["integrations"][0]["connected"] is True
        assert listed["data"]["connections"][0]["scopes"] == ["repo", "read:org"]

    async def test_the_owner_can_disconnect(self, env, provider, user_context):
        module = make_module(env, {"github": GITHUB})
        await connect_github(module, provider)
        connection_id = module._kirak.rows("integration_connections")[0]["id"]
        result = await module.disconnect({"integration": "github", "connection_id": connection_id})
        assert result["data"]["deleted"] is True
        assert module._kirak.rows("integration_connections") == []

    async def test_another_user_cannot_disconnect_it(self, env, provider, user_context):
        module = make_module(env, {"github": GITHUB})
        await connect_github(module, provider)
        connection_id = module._kirak.rows("integration_connections")[0]["id"]
        token = set_user_context({"user_id": 99, "role": "user"})
        try:
            with pytest.raises(KirakException) as refused:
                await module.disconnect({"integration": "github", "connection_id": connection_id})
        finally:
            reset_user_context(token)
        assert refused.value.code == "INTEGRATION_CONNECTION_NOT_FOUND"
        assert len(module._kirak.rows("integration_connections")) == 1

    async def test_disconnect_all_removes_every_connection_of_a_user(self, env, provider, user_context):
        module = make_module(env, {"github": GITHUB})
        await connect_github(module, provider)
        assert await module.disconnect_all(7) == 1
        assert module._kirak.rows("integration_connections") == []

    async def test_disconnect_all_audits_each_removed_row(self, env, provider, user_context, monkeypatch):
        """The call apps make when deleting a user leaves the same trail as one disconnect, by the system."""
        events = []
        monkeypatch.setattr("kirak.integrations.operations.connections.emit_audit_event",
                            lambda event, **kwargs: events.append((event, kwargs)))
        weather = {"type": "api_key", "base_url": "https://api.weather.example", "key_owner": "user"}
        module = make_module(env, {"github": GITHUB, "weather": weather})
        await connect_github(module, provider)
        await module.save_key({"integration": "weather", "api_key": "sk-live-1234567890abcdef"})
        github_id, weather_id = [r["id"] for r in module._kirak.rows("integration_connections")]
        assert await module.disconnect_all(7) == 2
        assert events == [
            ("integrations.disconnected", {"actor_id": "system", "metadata": {
                "integration": "github", "connection_id": github_id, "user_id": "7"}}),
            ("integrations.key_removed", {"actor_id": "system", "metadata": {
                "integration": "weather", "connection_id": weather_id, "user_id": "7"}}),
        ]

    async def test_a_failed_revoke_still_deletes_the_row(self, env, provider, tmp_path, monkeypatch):
        profile_dir = tmp_path / "integrations"
        profile_dir.mkdir()
        (profile_dir / "revoking.json").write_text(json.dumps({
            "profile_version": 1, "name": "revoking", "title": "Revoking", "docs_url": "https://docs.rv.example",
            "auth": {"type": "oauth2", "authorize_url": "https://auth.rv.example/authorize",
                     "token_url": "https://auth.rv.example/token", "revoke_url": "https://auth.rv.example/revoke"},
            "api": {"base_url": "https://api.rv.example"}, "secrets": {"client_secret": {"label": "Client secret", "where": "Developer console > your app"}},
        }), encoding="utf-8")
        module = make_module(tmp_path, {"revoking": {"type": "oauth2", "profile": "revoking", "client_id": "c"}},
                             path=str(tmp_path / "kirak.json"))
        provider.answers["/token"] = (200, {"access_token": "t", "token_type": "bearer", "refresh_token": "r"})
        provider.answers["/revoke"] = (503, {"error": "down"})
        token = set_user_context({"user_id": 7, "role": "user"})
        try:
            opened = await open_link(module, await start(module, name="revoking"), name="revoking")
            await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name="revoking")
            row_id = module._kirak.rows("integration_connections")[0]["id"]
            await module.disconnect({"integration": "revoking", "connection_id": row_id})
        finally:
            reset_user_context(token)
        revoke = next(r for r in provider.calls if r.url.path == "/revoke")
        assert b"token_type_hint=refresh_token" in revoke.content
        assert module._kirak.rows("integration_connections") == []


class TestBundledSalesforce:
    """External Client Apps force refresh token rotation, and disconnect revokes the grant."""

    def _instance(self, env, monkeypatch, settings=None):
        monkeypatch.setenv("KIRAK_INTEGRATION_SALESFORCE_CLIENT_SECRET", "s")
        config = {"type": "oauth2", "profile": "salesforce", "client_id": "c"}
        if settings:
            config["settings"] = settings
        return make_module(env, {"salesforce": config}).instance("salesforce")

    def test_rotation_is_declared(self, env, monkeypatch):
        assert self._instance(env, monkeypatch).refresh_rotates is True

    async def test_the_account_comes_from_userinfo(self, env, provider, user_context, monkeypatch):
        """The id is the user id and the label the username, read on the instance host."""
        monkeypatch.setenv("KIRAK_INTEGRATION_SALESFORCE_CLIENT_SECRET", "s")
        module = make_module(env, {"salesforce": {"type": "oauth2", "profile": "salesforce", "client_id": "c"}})
        provider.answers["/services/oauth2/token"] = (200, {
            "access_token": "00D!at", "refresh_token": "rt", "token_type": "Bearer",
            "instance_url": "https://acme.my.salesforce.com",
            "id": "https://login.salesforce.com/id/00Dxx0000001gPL/005xx000001X8Uz"})
        provider.answers["/services/oauth2/userinfo"] = (200, {
            "user_id": "005xx000001X8Uz", "organization_id": "00Dxx0000001gPL",
            "preferred_username": "ana@acme.example", "email": "ana@acme.example"})
        opened = await open_link(module, await start(module, name="salesforce"), name="salesforce")
        scope = parse_qs(urlsplit(opened["authorize_url"]).query)["scope"][0].split()
        assert {"api", "id", "refresh_token"} <= set(scope)
        result = await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"],
                              name="salesforce")
        assert result["status"] == "connected", result
        row = module._kirak.rows("integration_connections")[0]
        assert (row["account_id"], row["account_label"]) == ("005xx000001X8Uz", "ana@acme.example")
        lookup = next(r for r in provider.calls if r.url.path == "/services/oauth2/userinfo")
        assert lookup.url.host == "acme.my.salesforce.com" and lookup.headers["authorization"] == "Bearer 00D!at"

    @pytest.mark.parametrize("settings, host", [(None, "login.salesforce.com"),
                                                ({"login_host": "test.salesforce.com"}, "test.salesforce.com")])
    async def test_revoke_goes_to_the_login_host(self, env, provider, monkeypatch, settings, host):
        salesforce = self._instance(env, monkeypatch, settings)
        provider.answers["/services/oauth2/revoke"] = (200, {})
        await salesforce.revoke("r-1", "refresh_token", salesforce.value_sets(connection={}))
        revoke = next(r for r in provider.calls if r.url.path == "/services/oauth2/revoke")
        assert revoke.url.host == host and revoke.method == "POST"
        assert b"token=r-1" in revoke.content and b"token_type_hint=refresh_token" in revoke.content


class TestRateLimits:
    async def test_a_connect_past_its_limit_is_refused(self, env, user_context, monkeypatch):
        from fastapi.responses import JSONResponse

        async def exceeded(*args, **kwargs):
            return JSONResponse({"error": "rate"}, status_code=429), {}

        monkeypatch.setattr(limits, "enforce_rate_limit", exceeded)
        module = make_module(env, {"github": GITHUB})
        with pytest.raises(KirakException) as refused:
            await module.start_connect({"integration": "github", "return_to": RETURN_TO})
        assert refused.value.code == "INTEGRATION_RATE_LIMITED" and refused.value.status_code == 429


class TestModuleSurface:
    def test_the_operations_are_registered(self, env):
        module = make_module(env, {"github": GITHUB})
        assert set(module.operations) == {
            "_list_integrations", "_list_connections", "_start_connect", "_open_connect", "_finish_connect",
            "_disconnect", "_set_site", "_check_connection", "_get", "_post", "_put", "_patch", "_delete", "_save_key",
            "_handle_webhook",
        }

    def test_the_instance_names_follow_kirak_json(self, env):
        module = make_module(env, {"github": GITHUB})
        assert module.instance_names == ["github"]

    async def test_a_removed_instance_still_has_its_rows_deleted(self, env, user_context):
        module = make_module(env, {"github": GITHUB})
        module._kirak.rows("integration_connections").append({"id": 5, "integration": "gone", "user_id": 7,
                                                             "credentials": "", "connection_values": None,
                                                             "account_id": "1"})
        assert await connections.disconnect_all(module, 7) == 1
        assert module._kirak.rows("integration_connections") == []

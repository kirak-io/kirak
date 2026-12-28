# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Profile format additions found with the community profiles, each
checked here on a small profile of its own."""
import copy

from kirak.integrations.profile_files import PROFILE_HOST_NOT_ALLOWED, profile_problems, used_secrets

BASE = {
    "profile_version": 1,
    "name": "acme",
    "title": "Acme",
    "docs_url": "https://docs.acme.example",
    "auth": {"type": "oauth2", "authorize_url": "https://acme.example/authorize",
             "token_url": "https://acme.example/token"},
    "api": {"base_url": "https://api.acme.example/v1"},
    "secrets": {"client_secret": {"label": "Client secret", "where": "Developer console > your app"}},
}


def _profile(**changes):
    """BASE with the changes. Unless the changes set secrets, the profile declares the secrets it uses, so each test
    checks only its own rule."""
    profile = copy.deepcopy(BASE)
    for key, value in changes.items():
        profile[key] = value
    if "secrets" not in changes and isinstance(profile.get("auth"), dict):
        text = {"label": "Secret", "where": "Developer console > your app"}
        profile["secrets"] = {name: text for name in used_secrets(profile["auth"], profile.get("webhooks"))}
    return profile


def _codes(profile):
    return [p.code for p in profile_problems(profile, "acme.json")]


class TestRequestBodies:
    """Verify, account and connection requests may send a fixed JSON body, with POST only."""

    QUERY = {"query": "{ viewer { id } }"}

    def test_a_body_with_post_is_accepted(self):
        profile = _profile(verify={"method": "POST", "path": "/graphql", "body": self.QUERY},
                           account={"from": "request", "url": "https://api.acme.example/graphql", "method": "POST",
                                    "body": self.QUERY, "id": "data.viewer.id"})
        assert _codes(profile) == []

    def test_a_body_with_get_is_refused(self):
        assert _codes(_profile(verify={"method": "GET", "path": "/graphql", "body": self.QUERY})) == [
            "integration_profile_invalid"]

    def test_an_account_body_needs_post(self):
        profile = _profile(account={"from": "request", "url": "https://api.acme.example/graphql",
                                    "body": self.QUERY, "id": "data.viewer.id"})
        assert "integration_profile_invalid" in _codes(profile)

    def test_a_connection_value_may_be_read_with_a_body(self):
        connection = {"org": {"from": "request", "url": "https://api.acme.example/graphql", "method": "POST",
                              "body": self.QUERY, "path": "data.org.id", "pattern": "^[a-z0-9-]+$"}}
        assert _codes(_profile(connection=connection)) == []


class TestErrorsPath:
    """A 200 whose errors list is not empty is a failure when the profile names errors_path."""

    def _answer(self, body, errors):
        import httpx

        from kirak.integrations.provider_errors import classify
        return classify(httpx.Response(200, json=body), errors)

    def test_an_empty_or_missing_list_is_ok(self):
        assert self._answer({"data": {"x": 1}}, {"errors_path": "errors"}).kind == "ok"
        assert self._answer({"data": {"x": 1}, "errors": []}, {"errors_path": "errors"}).kind == "ok"

    def test_a_listed_error_is_a_failure_with_its_code(self):
        body = {"errors": [{"extensions": {"code": "AUTHENTICATION_ERROR"}}]}
        answer = self._answer(body, {"errors_path": "errors", "code_path": "errors.0.extensions.code",
                                     "token_invalid": ["AUTHENTICATION_ERROR"]})
        assert answer.kind == "token_invalid" and answer.code == "AUTHENTICATION_ERROR"

    def test_without_errors_path_a_200_stays_ok(self):
        assert self._answer({"errors": [{"message": "x"}]}, {}).kind == "ok"


class TestWebhookEventFromBody:
    """Event and delivery_id take a header or a body path, exactly one."""

    SIG = {"header": "X-Sig"}

    def test_a_path_is_accepted(self):
        hooks = {"signature": self.SIG, "event": {"path": "type"}, "delivery_id": {"path": "id"}}
        assert _codes(_profile(webhooks=hooks)) == []

    def test_both_or_neither_is_refused(self):
        both = {"signature": self.SIG, "event": {"header": "X-Event", "path": "type"}}
        neither = {"signature": self.SIG, "delivery_id": {}}
        assert _codes(_profile(webhooks=both)) == ["integration_profile_invalid"]
        assert _codes(_profile(webhooks=neither)) == ["integration_profile_invalid"]

    def test_event_and_delivery_id_are_read_from_the_body(self):
        from kirak.integrations.operations.webhook import delivery_id, event_name
        config = {"event": {"path": "type", "action_path": "data.action"}, "delivery_id": {"path": "id"}}
        data = {"type": "invoice", "id": 42, "data": {"action": "paid"}}
        assert event_name(config, {}, data) == "invoice.paid"
        assert delivery_id(config, {}, b"{}", data) == "42"
        assert len(delivery_id(config, {}, b"{}", {"type": "x"})) == 64  # no id in the body: its hash


class TestSignatureParts:
    """A signature header of key=value parts, with the timestamp inside it."""

    SECRET = "s3cret"

    def _scheme(self, **extra):
        from kirak.core.webhooks import scheme_from_config
        return scheme_from_config({"header": "Stripe-Signature", "parts": {"signature": "v1", "timestamp": "t"},
                                   "signed": "{timestamp}.{body}", "timestamp": {"tolerance": 300}, **extra})

    def _sign(self, ts, body=b'{"a":1}'):
        import hashlib
        import hmac
        return hmac.new(self.SECRET.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()

    def _verify(self, header, now, body=b'{"a":1}'):
        from kirak.core.webhooks import verify_signature
        verify_signature(self._scheme(), secret=self.SECRET, headers={"Stripe-Signature": header}, body=body,
                         method="POST", url="https://x.example/h", now=now)

    def test_a_matching_digest_passes(self):
        self._verify(f"t=1700000000,v1={self._sign(1700000000)}", now=1700000010)

    def test_any_of_two_digests_passes(self):
        """A secret being rotated: the service sends a v1 for each."""
        self._verify(f"t=1700000000,v1={'0' * 64},v1={self._sign(1700000000)}", now=1700000010)

    def test_a_wrong_digest_a_late_time_or_a_missing_part_is_refused(self):
        import pytest

        from kirak.core.webhooks import WebhookRejected
        good = self._sign(1700000000)
        for header, now in ((f"t=1700000000,v1={'0' * 64}", 1700000010),
                            (f"t=1700000000,v1={good}", 1700009999),
                            (f"v1={good}", 1700000010),
                            ("t=1700000000", 1700000010)):
            with pytest.raises(WebhookRejected):
                self._verify(header, now)

    def test_a_timestamp_needs_a_header_or_a_part(self):
        import pytest

        from kirak.core.webhooks import scheme_from_config
        with pytest.raises(ValueError):
            scheme_from_config({"header": "X-Sig", "signed": "{timestamp}.{body}", "timestamp": {"tolerance": 60}})

    def test_the_profile_schema_accepts_parts(self):
        hooks = {"signature": {"header": "Calendly-Webhook-Signature", "parts": {"signature": "v1", "timestamp": "t"},
                               "signed": "{timestamp}.{body}", "timestamp": {"tolerance": 180}}}
        assert _codes(_profile(webhooks=hooks)) == []


class TestClientIdPlaceholder:
    """{client_id} is the instance's own client id, in a header or a URL's path or query only."""

    def test_in_a_header_or_a_path_it_is_accepted(self):
        auth = {**BASE["auth"], "revoke_url": "https://acme.example/applications/{client_id}/grant"}
        profile = _profile(auth=auth, api={"base_url": "https://api.acme.example/v1",
                                           "default_headers": {"Client-Id": "{client_id}"}})
        assert _codes(profile) == []

    def test_in_a_host_it_is_refused(self):
        auth = {**BASE["auth"], "token_url": "https://{client_id}.acme.example/token"}
        assert _codes(_profile(auth=auth)) == ["integration_profile_placeholder"]
        hosts = _profile(api={"base_url": "https://api.acme.example/v1", "allowed_hosts": ["{client_id}.acme.example"]})
        assert "integration_profile_placeholder" in _codes(hosts)

    def test_an_api_key_profile_cannot_use_it(self):
        profile = _profile(auth={"type": "api_key", "key": {"in": "header", "name": "X-Key"}},
                           api={"base_url": "https://api.acme.example/v1",
                                "default_headers": {"Client-Id": "{client_id}"}})
        assert _codes(profile) == ["integration_profile_placeholder"]

    def test_fill_uses_the_instance_value_never_another(self):
        import pytest

        from kirak.core.exceptions import ConfigurationError
        from kirak.integrations.profile_rules import fill
        assert fill("/apps/{client_id}/grant", {"client": {"id": "abc"}}, {}) == "/apps/abc/grant"
        with pytest.raises(ConfigurationError):
            fill("/apps/{client_id}", {"client": {}}, {})


class TestLookupHosts:
    """A lookup URL off the host list is reported by validate, not after a user signs in."""

    def test_a_lookup_on_the_base_url_host_passes(self):
        profile = _profile(account={"from": "request", "url": "https://api.acme.example/v1/me", "id": "id"})
        assert _codes(profile) == []

    def test_a_lookup_on_another_host_is_reported(self):
        profile = _profile(account={"from": "request", "url": "https://login.acme.example/userinfo", "id": "sub"})
        problems = profile_problems(profile, "acme.json")
        assert [p.code for p in problems] == [PROFILE_HOST_NOT_ALLOWED]
        assert "login.acme.example" in problems[0].message and problems[0].path == "account.url"

    def test_allowed_hosts_covers_it(self):
        profile = _profile(account={"from": "request", "url": "https://login.acme.example/userinfo", "id": "sub"},
                           api={"base_url": "https://api.acme.example/v1", "allowed_hosts": ["login.acme.example"]})
        assert _codes(profile) == []

    def test_a_wildcard_covers_a_subdomain(self):
        profile = _profile(account={"from": "request", "url": "https://login.acme.example/userinfo", "id": "sub"},
                           api={"base_url": "https://api.acme.example/v1", "allowed_hosts": ["*.acme.example"]})
        assert _codes(profile) == []

    def test_a_placeholder_host_matches_the_same_placeholder(self):
        """Docusign: the userinfo host is a setting, allowed by the same placeholder in allowed_hosts."""
        settings = {"auth_host": {"description": "d", "default": "a.acme.example", "pattern": "^a\\.acme\\.example$"}}
        lookup = {"from": "request", "url": "https://{settings.auth_host}/userinfo", "id": "sub"}
        missing = _profile(settings=settings, account=lookup)
        assert _codes(missing) == [PROFILE_HOST_NOT_ALLOWED]
        allowed = _profile(settings=settings, account=lookup,
                           api={"base_url": "https://api.acme.example/v1", "allowed_hosts": ["{settings.auth_host}"]})
        assert _codes(allowed) == []

    def test_a_connection_value_host_in_the_base_url(self):
        """Pipedrive: the base_url and the lookup both start with the same connection value."""
        connection = {"api_domain": {"from": "token", "path": "api_domain", "pattern": "^https://[a-z]+\\.acme\\.example$"}}
        profile = _profile(connection=connection,
                           account={"from": "request", "url": "{connection.api_domain}/v1/me", "id": "id"},
                           api={"base_url": "{connection.api_domain}/v1"})
        assert _codes(profile) == []

    def test_a_connection_value_read_by_a_request_is_checked(self):
        connection = {"site": {"from": "request", "url": "https://other.example/sites", "path": "0.id",
                               "pattern": "^[a-z0-9-]+$"}}
        problems = profile_problems(_profile(connection=connection), "acme.json")
        assert [p.path for p in problems] == ["connection.site.url"]

    def test_the_expiry_lookup_is_checked(self):
        auth = {**BASE["auth"], "expiry_lookup": {"url": "https://meta.other.example/token", "path": "expires_in"}}
        problems = profile_problems(_profile(auth=auth), "acme.json")
        assert [p.path for p in problems] == ["auth.expiry_lookup.url"]


class TestUserAgent:
    """Every outbound request carries the app's own User-Agent, built from kirak.json."""

    def test_the_format(self):
        from kirak.core.http import DEFAULT_USER_AGENT, user_agent_for
        assert user_agent_for("Acme CRM", "1.4.0", "https://app.acme.example/", "acme") == (
            f"Acme-CRM/1.4.0 (+https://app.acme.example) {DEFAULT_USER_AGENT}")

    def test_the_default_title_gives_way_to_the_project_name(self):
        from kirak.core.http import DEFAULT_USER_AGENT, user_agent_for
        assert user_agent_for("Kirak API", "1.0.0", "", "acme-crm") == f"acme-crm/1.0.0 {DEFAULT_USER_AGENT}"
        assert user_agent_for("", "", "", "") == DEFAULT_USER_AGENT

    def test_header_breaking_characters_are_replaced(self):
        from kirak.core.http import user_agent_for
        assert user_agent_for("A/B (x)\r\nEvil: 1", "1", "", "").startswith("A-B--x---Evil--1/1 ")

    async def test_every_client_sends_it_and_a_request_may_override(self, monkeypatch):
        import httpx

        from kirak.core import http
        seen = []

        def answer(request):
            seen.append(request.headers["user-agent"])
            return httpx.Response(200)

        monkeypatch.setattr(http, "_user_agent", "App/1 (+https://a.example) Kirak/0")
        async with http.client(allowed_hosts=["x.example"], transport=httpx.MockTransport(answer)) as client:
            await client.get("https://x.example/")
            await client.get("https://x.example/", headers={"User-Agent": "Own/2"})
        assert seen == ["App/1 (+https://a.example) Kirak/0", "Own/2"]


class TestTokenWebhooks:
    """A service that sends the shared secret itself (GitLab's X-Gitlab-Token), with a validate warning."""

    def _verify(self, header_value):
        from kirak.core.webhooks import scheme_from_config, verify_signature
        verify_signature(scheme_from_config({"kind": "token", "header": "X-Gitlab-Token"}), secret="long-random",
                         headers={"X-Gitlab-Token": header_value}, body=b"{}", method="POST", url="https://x/h")

    def test_the_right_token_passes_and_any_other_is_refused(self):
        import pytest

        from kirak.core.webhooks import WebhookRejected
        self._verify("long-random")
        for wrong in ("long-randoM", "", "long-random "):
            with pytest.raises(WebhookRejected):
                self._verify(wrong)

    def test_a_token_scheme_takes_no_hmac_fields(self):
        import pytest

        from kirak.core.webhooks import scheme_from_config
        with pytest.raises(ValueError):
            scheme_from_config({"kind": "token", "header": "X-T", "signed": "{body}"})
        bad = {"signature": {"kind": "token", "header": "X-T", "timestamp": {"header": "X-Ts", "tolerance": 60}}}
        assert _codes(_profile(webhooks=bad)) == ["integration_profile_invalid"]

    def test_validate_warns_and_the_profile_still_loads(self, tmp_path):
        import json

        from kirak.integrations.profile_files import WEBHOOK_TOKEN_SIGNATURE, project_profiles
        profile = _profile(webhooks={"signature": {"kind": "token", "header": "X-Gitlab-Token"}})
        problems = profile_problems(profile, "acme.json")
        assert [(p.code, p.severity) for p in problems] == [(WEBHOOK_TOKEN_SIGNATURE, "warning")]
        (tmp_path / "integrations").mkdir()
        (tmp_path / "integrations" / "acme.json").write_text(json.dumps(profile), encoding="utf-8")
        profiles, found = project_profiles(tmp_path)
        assert "acme" in profiles and [p.code for p in found] == [WEBHOOK_TOKEN_SIGNATURE]


from tests.test_integrations.test_connect_flow import (  # noqa: E402,F401  (fixtures)
    GITHUB, connect_github, env, finish, make_module, open_link, provider, query, start, user_context,
)


class TestRevoke:
    """auth.revoke describes a revoke that is not RFC 7009; revoke_url alone still means RFC 7009."""

    def test_the_schema_rules(self):
        standard = _profile(auth={**BASE["auth"], "revoke_url": "https://acme.example/revoke"})
        assert _codes(standard) == []
        no_url = _profile(auth={**BASE["auth"], "revoke": {"method": "DELETE"}})
        assert _codes(no_url) == ["integration_profile_invalid"]
        bodyless = _profile(auth={**BASE["auth"], "revoke_url": "https://acme.example/revoke",
                                  "revoke": {"format": "none"}})
        assert _codes(bodyless) == ["integration_profile_invalid"]  # no body needs the bearer credential

    async def test_github_deletes_the_grant_with_basic_auth_and_a_json_body(self, env, provider, user_context):
        import base64
        import json

        module = make_module(env, {"github": GITHUB})
        await connect_github(module, provider)
        row = module._kirak.rows("integration_connections")[0]
        provider.answers["/applications/Iv1.test/grant"] = (204, {})
        await module.disconnect({"integration": "github", "connection_id": row["id"]})
        revoke = next(r for r in provider.calls if r.url.path == "/applications/Iv1.test/grant")
        assert revoke.method == "DELETE" and revoke.url.host == "api.github.com"
        assert base64.b64decode(revoke.headers["authorization"].split(" ")[1]) == b"Iv1.test:gh-secret"
        assert json.loads(revoke.content) == {"access_token": "gho_test"}
        assert module._kirak.rows("integration_connections") == []

    async def test_dropbox_revokes_with_the_token_as_bearer_and_no_body(self, env, provider, user_context,
                                                                       monkeypatch):
        monkeypatch.setenv("KIRAK_INTEGRATION_DROPBOX_CLIENT_SECRET", "db-secret")
        module = make_module(env, {"dropbox": {"type": "oauth2", "profile": "dropbox", "client_id": "db"}})
        provider.answers["/oauth2/token"] = (200, {"access_token": "sl.token", "token_type": "bearer",
                                                   "expires_in": 14400, "refresh_token": "rt"})
        provider.answers["/2/users/get_current_account"] = (200, {"account_id": "dbid:1", "email": "a@x.example"})
        opened = await open_link(module, await start(module, name="dropbox"), name="dropbox")
        await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name="dropbox")
        row = module._kirak.rows("integration_connections")[0]
        provider.answers["/2/auth/token/revoke"] = (200, None)
        await module.disconnect({"integration": "dropbox", "connection_id": row["id"]})
        revoke = next(r for r in provider.calls if r.url.path == "/2/auth/token/revoke")
        assert revoke.method == "POST" and revoke.headers["authorization"] == "Bearer sl.token"
        assert revoke.content == b""

    async def test_a_body_with_client_credentials_and_another_field_name(self, env, provider):
        """Webflow's shape: JSON with client_id, client_secret and access_token."""
        import json

        from kirak.integrations.providers.oauth2 import OAuth2Integration
        profile = _profile(auth={**BASE["auth"], "revoke_url": "https://acme.example/revoke",
                                 "revoke": {"client_auth": "body", "format": "json", "token_param": "access_token"}})
        from kirak.integrations.profile_rules import merge
        config = {"name": "acme", "type": "oauth2", "client_id": "cid", "client_secret": "cs"}

        class _Module:
            def effective_config(self, instance):
                return merge(profile, instance)

        acme = OAuth2Integration(config, _Module())
        provider.answers["/revoke"] = (200, {})
        await acme.revoke("at-1", "access_token", acme.value_sets())
        sent = next(r for r in provider.calls if r.url.path == "/revoke")
        assert json.loads(sent.content) == {"access_token": "at-1", "client_id": "cid", "client_secret": "cs"}
        assert "authorization" not in sent.headers


class TestBodyPaging:
    """Lists that are POST endpoints page with the cursor in a JSON body: Dropbox posts it alone to a
    continue path, Notion adds it to the first body; has_more ends the paging."""

    async def _dropbox(self, env, provider, monkeypatch):
        monkeypatch.setenv("KIRAK_INTEGRATION_DROPBOX_CLIENT_SECRET", "db-secret")
        module = make_module(env, {"dropbox": {"type": "oauth2", "profile": "dropbox", "client_id": "db"}})
        provider.answers["/oauth2/token"] = (200, {"access_token": "sl.token", "token_type": "bearer",
                                                   "expires_in": 14400, "refresh_token": "rt"})
        provider.answers["/2/users/get_current_account"] = (200, {"account_id": "dbid:1", "email": "a@x.example"})
        opened = await open_link(module, await start(module, name="dropbox"), name="dropbox")
        await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name="dropbox")
        provider.calls.clear()
        return module

    async def test_dropbox_posts_the_cursor_to_the_continue_path(self, env, provider, user_context, monkeypatch):
        import json

        module = await self._dropbox(env, provider, monkeypatch)
        provider.answers["/2/files/list_folder"] = (200, {"entries": [{"name": "a"}, {"name": "b"}],
                                                          "cursor": "c1", "has_more": True})
        provider.answers["/2/files/list_folder/continue"] = (200, {"entries": [{"name": "c"}],
                                                                   "cursor": "c2", "has_more": False})
        names = [item["name"] async for item in module.paginate("dropbox", "/files/list_folder",
                                                                 body={"path": ""})]
        assert names == ["a", "b", "c"]
        first, following = provider.calls[0], provider.calls[1]
        assert first.method == "POST" and json.loads(first.content) == {"path": "", "limit": 2000}
        assert following.url.path == "/2/files/list_folder/continue"
        assert json.loads(following.content) == {"cursor": "c1"}
        assert len(provider.calls) == 2  # has_more false: no third request, though a cursor came back

    def _notion_like(self, env):
        import json

        profile = {
            "profile_version": 1, "name": "acme", "title": "Acme", "docs_url": "https://docs.acme.example",
            "auth": {"type": "oauth2", "authorize_url": "https://acme.example/authorize",
                     "token_url": "https://acme.example/token"},
            "api": {"base_url": "https://api.acme.example/v1"}, "secrets": {"client_secret": {"label": "Client secret", "where": "Developer console > your app"}},
            "pagination": {"style": "cursor", "param": "start_cursor", "next": "next_cursor", "more": "has_more",
                           "size_param": "page_size", "max_size": 100, "items_path": "results"},
        }
        (env / "integrations").mkdir(exist_ok=True)
        (env / "integrations" / "acme.json").write_text(json.dumps(profile), encoding="utf-8")
        (env / "kirak.json").write_text("{}", encoding="utf-8")
        return make_module(env, {"acme": {"type": "oauth2", "profile": "acme", "client_id": "c"}},
                           path=str(env / "kirak.json"))

    async def _connect_acme(self, module, provider, monkeypatch):
        monkeypatch.setenv("KIRAK_INTEGRATION_ACME_CLIENT_SECRET", "s")
        provider.answers["/token"] = (200, {"access_token": "t", "token_type": "bearer"})
        opened = await open_link(module, await start(module, name="acme"), name="acme")
        await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name="acme")
        provider.calls.clear()

    async def test_notion_adds_the_cursor_to_the_first_body(self, env, provider, user_context, monkeypatch):
        import json

        module = self._notion_like(env)
        await self._connect_acme(module, provider, monkeypatch)

        def search(request):
            sent = json.loads(request.content)
            if sent.get("start_cursor") == "n1":
                return {"results": [{"id": 3}], "next_cursor": None, "has_more": False}
            return {"results": [{"id": 1}, {"id": 2}], "next_cursor": "n1", "has_more": True}
        provider.answers["/v1/search"] = (200, search)
        ids = [item["id"] async for item in module.paginate("acme", "/search", body={"query": "plan"})]
        assert ids == [1, 2, 3]
        assert [json.loads(r.content) for r in provider.calls] == [
            {"query": "plan", "page_size": 100},
            {"query": "plan", "page_size": 100, "start_cursor": "n1"}]
        assert all(r.method == "POST" and r.url.path == "/v1/search" for r in provider.calls)

    async def test_without_a_body_the_cursor_stays_in_the_query(self, env, provider, user_context, monkeypatch):
        module = self._notion_like(env)
        await self._connect_acme(module, provider, monkeypatch)

        def users(request):
            if request.url.params.get("start_cursor") == "u1":
                return {"results": [{"id": 2}], "has_more": False}
            return {"results": [{"id": 1}], "next_cursor": "u1", "has_more": True}
        provider.answers["/v1/users"] = (200, users)
        ids = [item["id"] async for item in module.paginate("acme", "/users")]
        assert ids == [1, 2] and all(r.method == "GET" for r in provider.calls)

    async def test_a_body_with_a_url_style_is_refused(self, env, provider, user_context):
        import pytest

        from kirak.core.exceptions import ConfigurationError
        module = make_module(env, {"github": GITHUB})
        with pytest.raises(ConfigurationError):
            async for _ in module.paginate("github", "/user/repos", body={"x": 1}):
                pass

    def test_the_schema_takes_more_and_continue_path(self):
        pagination = {"style": "cursor", "param": "cursor", "next": "cursor", "more": "has_more",
                      "continue_path": "/files/list_folder/continue"}
        assert _codes(_profile(pagination=pagination)) == []
        assert _codes(_profile(pagination={**pagination, "continue_path": "no-slash"})) == [
            "integration_profile_invalid"]


class TestConnectAfterConnect:
    """{connect.x} is gone after the connect, so a URL used later (refresh, revoke, API calls) is refused."""

    def test_token_url_with_connect_needs_its_own_refresh_url(self):
        from kirak.integrations.profile_files import PROFILE_CONNECT_AFTER_CONNECT
        connect = {"connect": {"shop": {"description": "Shop", "pattern": "^[a-z]+$"}}}
        auth = {**BASE["auth"], "token_url": "https://{connect.shop}.acme.example/token"}
        assert _codes(_profile(auth=auth, **connect)) == [PROFILE_CONNECT_AFTER_CONNECT]
        connection = {"connection": {"shop": {"from": "connect", "key": "shop", "pattern": "^[a-z]+$"}}}
        fixed = {**auth, "refresh_url": "https://{connection.shop}.acme.example/token"}
        assert _codes(_profile(auth=fixed, **connect, **connection)) == []

    def test_api_and_revoke_urls_may_not_use_connect(self):
        from kirak.integrations.profile_files import PROFILE_CONNECT_AFTER_CONNECT
        connect = {"connect": {"shop": {"description": "Shop", "pattern": "^[a-z]+$"}}}
        api = {"base_url": "https://{connect.shop}.acme.example/v1"}
        assert _codes(_profile(api=api, **connect)) == [PROFILE_CONNECT_AFTER_CONNECT]
        auth = {**BASE["auth"], "revoke_url": "https://acme.example/revoke/{connect.shop}"}
        assert _codes(_profile(auth=auth, **connect)) == [PROFILE_CONNECT_AFTER_CONNECT]

    def test_the_authorize_url_may_use_connect(self):
        connect = {"connect": {"shop": {"description": "Shop", "pattern": "^[a-z]+$"}}}
        auth = {**BASE["auth"], "authorize_url": "https://{connect.shop}.acme.example/authorize"}
        assert _codes(_profile(auth=auth, **connect)) == []


class TestShopifyTokens:
    """Shopify asks for an expiring token at connect, and refreshes at the
    connected shop's host from the saved connection value."""

    async def test_the_exchange_asks_for_an_expiring_token_and_the_refresh_goes_to_the_shop(
            self, env, provider, user_context, monkeypatch):
        from datetime import datetime, timedelta, timezone
        from urllib.parse import parse_qs

        monkeypatch.setenv("KIRAK_INTEGRATION_SHOPIFY_CLIENT_SECRET", "shp-secret")
        module = make_module(env, {"shopify": {"type": "oauth2", "profile": "shopify", "client_id": "shp-app"}})
        provider.answers["/admin/oauth/access_token"] = (200, {
            "access_token": "shpat_1", "scope": "read_products", "expires_in": 3600, "refresh_token": "shprt_1"})
        opened = await open_link(module, await start(module, name="shopify", connect={"shop": "kirak-lt"}),
                                 name="shopify")
        await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name="shopify")
        exchange = parse_qs(provider.calls[-1].content.decode())
        assert exchange["expiring"] == ["1"] and exchange["grant_type"] == ["authorization_code"]

        row = module._kirak.rows("integration_connections")[0]
        row["expires_at"] = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=5)
        provider.calls.clear()
        provider.answers["/admin/oauth/access_token"] = (200, {
            "access_token": "shpat_2", "expires_in": 3600, "refresh_token": "shprt_2"})
        provider.answers["/admin/api/2025-01/shop.json"] = (200, {"shop": {}})
        async with module.client("shopify") as api:
            await api.get("/shop.json")
        refresh = provider.calls[0]
        assert refresh.url.host == "kirak-lt.myshopify.com" and refresh.url.path == "/admin/oauth/access_token"
        sent = parse_qs(refresh.content.decode())
        assert sent["grant_type"] == ["refresh_token"] and "expiring" not in sent

    def test_profile_params_cannot_replace_the_grant_fields(self, env, monkeypatch):
        import json

        profile = _profile(auth={**BASE["auth"], "token_params": {"grant_type": "password", "audience": "api"},
                                 "refresh_params": {"refresh_token": "x"}})
        (env / "integrations").mkdir(exist_ok=True)
        (env / "integrations" / "acme.json").write_text(json.dumps(profile), encoding="utf-8")
        (env / "kirak.json").write_text("{}", encoding="utf-8")
        monkeypatch.setenv("KIRAK_INTEGRATION_ACME_CLIENT_SECRET", "s")
        acme = make_module(env, {"acme": {"type": "oauth2", "profile": "acme", "client_id": "c"}},
                           path=str(env / "kirak.json")).instance("acme")
        assert acme.token_params == {"grant_type": "password", "audience": "api"}
        assert acme.refresh_params == {"refresh_token": "x"}

    async def test_the_grant_fields_win_on_the_wire(self, env, provider, user_context, monkeypatch):
        import json
        from urllib.parse import parse_qs

        profile = _profile(auth={**BASE["auth"], "token_params": {"grant_type": "password", "audience": "api"}})
        (env / "integrations").mkdir(exist_ok=True)
        (env / "integrations" / "acme.json").write_text(json.dumps(profile), encoding="utf-8")
        (env / "kirak.json").write_text("{}", encoding="utf-8")
        monkeypatch.setenv("KIRAK_INTEGRATION_ACME_CLIENT_SECRET", "s")
        module = make_module(env, {"acme": {"type": "oauth2", "profile": "acme", "client_id": "c"}},
                             path=str(env / "kirak.json"))
        provider.answers["/token"] = (200, {"access_token": "t", "token_type": "bearer"})
        opened = await open_link(module, await start(module, name="acme"), name="acme")
        await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name="acme")
        sent = parse_qs(next(r for r in provider.calls if r.url.path == "/token").content.decode())
        assert sent["grant_type"] == ["authorization_code"] and sent["audience"] == ["api"]


class TestRateLimitPatterns:
    """A rate_limit field is a header name, or a header and a pattern whose first capture group is
    the value; used gives the calls left as the limit less the used (Shopify 32/40, Salesforce api-usage=18/5000)."""

    @staticmethod
    def _read(spec, **headers):
        import httpx

        from kirak.integrations.quota import _read
        return _read(spec, httpx.Response(200, headers=headers))

    def test_a_header_name_reads_the_whole_value(self):
        assert self._read({"remaining": "X-Left", "limit": "X-Max"}, **{"X-Left": "598.0", "X-Max": "600"})[:2] == (
            598, 600)

    def test_a_pattern_reads_its_capture_group(self):
        spec = {"used": {"header": "X-Use", "pattern": "^(\\d+),"}, "limit": {"header": "X-Lim", "pattern": ",(\\d+)$"}}
        assert self._read(spec, **{"X-Use": "314,27536", "X-Lim": "600,30000"})[:2] == (29686, 30000)
        # Without a capture group, the whole match is the value.
        assert self._read({"limit": {"header": "X-Lim", "pattern": "\\d+"}}, **{"X-Lim": "q=40;w=1"})[1] == 40
        reset = self._read({"reset": {"header": "X-Q", "pattern": "reset=(\\w+)"}}, **{"X-Q": "left=3;reset=6m0s"})[2]
        assert reset is not None and 350 < reset - __import__("time").time() <= 360

    def test_remaining_wins_over_used(self):
        spec = {"remaining": "X-Left", "used": {"header": "X-Use", "pattern": "(\\d+)"}, "limit": "X-Max"}
        assert self._read(spec, **{"X-Left": "5", "X-Use": "1", "X-Max": "10"})[:2] == (5, 10)

    def test_what_cannot_be_read_changes_nothing(self):
        used = {"used": {"header": "X-Use", "pattern": "(\\d+)/"}, "limit": {"header": "X-Use", "pattern": "/(\\d+)"}}
        for value in ("", "32", "a/40", "32/", "/40"):
            assert self._read(used, **{"X-Use": value})[0] is None
        assert self._read(used)[:2] == (None, None)
        assert self._read({"limit": {"header": "X-Max", "pattern": "(bad"}}, **{"X-Max": "40"})[1] is None
        assert self._read({"limit": {"header": "X-Max", "pattern": "(\\d+)"}}, **{"X-Max": "x" * 600 + "40"})[1] is None

    def test_shopify_reports_its_bucket(self, env, monkeypatch):
        import httpx

        from kirak.integrations import quota
        monkeypatch.setenv("KIRAK_INTEGRATION_SHOPIFY_CLIENT_SECRET", "s")
        shopify = make_module(env, {"shopify": {"type": "oauth2", "profile": "shopify", "client_id": "s"}}
                              ).instance("shopify")
        quota.observe(shopify, 1, httpx.Response(200, headers={"X-Shopify-Shop-Api-Call-Limit": "32/40"}), "/")
        known = quota.quota_of(shopify, 1)
        assert (known.remaining, known.limit) == (8, 40)

    def test_salesforce_reports_its_daily_usage(self, env, monkeypatch):
        import httpx

        from kirak.integrations import quota
        monkeypatch.setenv("KIRAK_INTEGRATION_SALESFORCE_CLIENT_SECRET", "s")
        salesforce = make_module(env, {"salesforce": {"type": "oauth2", "profile": "salesforce", "client_id": "s"}}
                                 ).instance("salesforce")
        quota.observe(salesforce, 1, httpx.Response(200, headers={"Sforce-Limit-Info": "api-usage=18/5000"}), "/")
        known = quota.quota_of(salesforce, 1)
        assert (known.remaining, known.limit) == (4982, 5000)

    def test_the_schema_takes_a_name_or_a_header_and_pattern(self):
        good = {"used": {"header": "X", "pattern": "(\\d+)"}, "limit": "X-Max"}
        assert _codes(_profile(rate_limit=good)) == []
        for bad in ({"used_limit": "X"}, {"limit": {"header": "X"}}, {"limit": {"pattern": "(\\d+)"}},
                    {"limit": {"header": "X", "pattern": "(\\d+)", "unit": "ms"}}):
            assert _codes(_profile(rate_limit=bad)) == ["integration_profile_invalid"], bad


class TestGetHandshake:
    """A service that checks the webhook URL with a GET (Dropbox's challenge) gets the value echoed."""

    def _client(self, env, monkeypatch, handshake):
        import json

        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        webhooks = {"signature": {"header": "X-Acme-Signature", "algorithm": "hmac-sha256", "encoding": "hex", "signed": "{body}"}}
        if handshake:
            webhooks["handshake"] = handshake
        profile = _profile(webhooks=webhooks)
        (env / "integrations").mkdir(exist_ok=True)
        (env / "integrations" / "acme.json").write_text(json.dumps(profile), encoding="utf-8")
        (env / "kirak.json").write_text("{}", encoding="utf-8")
        monkeypatch.setenv("KIRAK_INTEGRATION_ACME_CLIENT_SECRET", "s")
        module = make_module(env, {"acme": {"type": "oauth2", "profile": "acme", "client_id": "c"}},
                             path=str(env / "kirak.json"))
        app = FastAPI()
        app.include_router(module.router(), prefix="/integrations")
        return TestClient(app, base_url="https://kirak.example")

    def test_the_challenge_is_echoed_as_text(self, env, provider, monkeypatch):
        client = self._client(env, monkeypatch, {"kind": "query", "param": "challenge"})
        response = client.get("/integrations/acme/webhooks", params={"challenge": "abc123"})
        assert response.status_code == 200 and response.text == "abc123"
        assert response.headers["content-type"].startswith("text/plain")
        assert response.headers["x-content-type-options"] == "nosniff"

    def test_a_get_that_is_not_a_handshake_is_405(self, env, provider, monkeypatch):
        client = self._client(env, monkeypatch, {"kind": "query", "param": "challenge"})
        response = client.get("/integrations/acme/webhooks")
        assert response.status_code == 405 and response.headers["allow"] == "POST"

    def test_a_body_handshake_is_not_answered_on_get(self, env, provider, monkeypatch):
        client = self._client(env, monkeypatch, {"kind": "body", "match": {"type": "url_verification"},
                                                 "answer": "challenge"})
        assert client.get("/integrations/acme/webhooks", params={"challenge": "x"}).status_code == 405


class TestMultipleAccountsNeedsAccount:
    """With multiple_accounts on and no account section, every connect would replace one row."""

    def _problems(self, tmp_path, cfg):
        from kirak.validation.integrations import check_integrations
        manifest = {"modules": ["integrations"], "integrations": {"providers": {"hub": cfg}}}
        return [p.code for p in check_integrations(tmp_path, manifest, ["integrations"])]

    def test_a_profile_without_account_is_an_error(self, tmp_path):
        from kirak.validation.integrations import MULTIPLE_ACCOUNTS_NO_ACCOUNT
        cfg = {"profile": "hubspot", "client_id": "h", "multiple_accounts": True}
        assert MULTIPLE_ACCOUNTS_NO_ACCOUNT in self._problems(tmp_path, cfg)
        assert MULTIPLE_ACCOUNTS_NO_ACCOUNT not in self._problems(tmp_path, {**cfg, "multiple_accounts": False})

    def test_a_profile_with_account_passes(self, tmp_path):
        from kirak.validation.integrations import MULTIPLE_ACCOUNTS_NO_ACCOUNT
        cfg = {"profile": "github", "client_id": "g", "multiple_accounts": True}
        assert MULTIPLE_ACCOUNTS_NO_ACCOUNT not in self._problems(tmp_path, cfg)


class TestTokenResponsePaths:
    """A token response whose refresh token, lifetime or scope is not next to the access token."""

    def test_the_default_reads_fields_next_to_the_access_token(self):
        from kirak.integrations.tokens import parse_token_response
        tokens = parse_token_response({"data": {"access_token": "a", "refresh_token": "r", "expires_in": 60}},
                                      "data.access_token")
        assert tokens.credentials["refresh_token"] == "r" and tokens.expires_in == 60

    def test_paths_point_anywhere_in_the_response(self):
        from kirak.integrations.tokens import parse_token_response
        body = {"tokens": {"accessToken": "a"}, "refreshToken": "r", "meta": {"ttl": 120, "scopes": "read write"}}
        tokens = parse_token_response(body, "tokens.accessToken", {
            "refresh_token_path": "refreshToken", "expires_in_path": "meta.ttl", "scope_path": "meta.scopes"})
        assert tokens.credentials["refresh_token"] == "r"
        assert tokens.expires_in == 120 and tokens.granted_scopes == ["read", "write"]

    def test_an_expiry_time_becomes_a_lifetime(self):
        import time

        from kirak.integrations.tokens import parse_token_response
        tokens = parse_token_response({"access_token": "a", "expires_at": int(time.time()) + 3600}, "access_token",
                                      {"expires_at_path": "expires_at"})
        assert 3590 <= tokens.expires_in <= 3600
        past = parse_token_response({"access_token": "a", "expires_at": 1}, "access_token",
                                    {"expires_at_path": "expires_at"})
        # A time already past is a token that has expired, not one that never does.
        assert past.expires_in == 1

    def test_a_lifetime_wins_over_an_expiry_time(self):
        from kirak.integrations.tokens import parse_token_response
        tokens = parse_token_response({"access_token": "a", "expires_in": 21600, "expires_at": 1}, "access_token",
                                      {"expires_at_path": "expires_at"})
        assert tokens.expires_in == 21600

    async def test_the_connect_saves_what_the_paths_find(self, env, provider, user_context, monkeypatch):
        import json

        profile = _profile(auth={**BASE["auth"], "token_path": "tokens.accessToken",
                                 "refresh_token_path": "refreshToken", "expires_in_path": "ttl"})
        (env / "integrations").mkdir(exist_ok=True)
        (env / "integrations" / "acme.json").write_text(json.dumps(profile), encoding="utf-8")
        (env / "kirak.json").write_text("{}", encoding="utf-8")
        monkeypatch.setenv("KIRAK_INTEGRATION_ACME_CLIENT_SECRET", "s")
        module = make_module(env, {"acme": {"type": "oauth2", "profile": "acme", "client_id": "c"}},
                             path=str(env / "kirak.json"))
        provider.answers["/token"] = (200, {"tokens": {"accessToken": "t"}, "refreshToken": "rt", "ttl": 600})
        opened = await open_link(module, await start(module, name="acme"), name="acme")
        await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name="acme")
        row = module._kirak.rows("integration_connections")[0]
        assert row["expires_at"] is not None
        assert module.instance("acme").token_fields == {"refresh_token_path": "refreshToken",
                                                        "expires_in_path": "ttl"}


class TestWebhookAlgorithms:
    """HMAC-SHA1 and HMAC-SHA512, base64 secrets, header values in the signed string, and the Standard
    Webhooks header format (Svix)."""

    def _verify(self, config, secret, headers, body=b"{}", now=None):
        from kirak.core.webhooks import scheme_from_config, verify_signature
        verify_signature(scheme_from_config(config), secret=secret, headers=headers, body=body, method="POST",
                         url="https://x/h", now=now)

    def test_sha1_and_sha512_match_the_rfc_vectors(self):
        body = b"what do ya want for nothing?"
        self._verify({"header": "X-Sig", "algorithm": "hmac-sha1"}, "Jefe",
                     {"X-Sig": "effcdf6ae5eb2fa2d27416d5f184df9c259a7c79"}, body)  # RFC 2202 case 2
        self._verify({"header": "X-Sig", "algorithm": "hmac-sha512"}, "Jefe", {"X-Sig": (
            "164b7a7bfcf819e2e395fbe73b56e0a387bd64222e831fd610270cd7ea2505549758bf75c05a994a6d034f65f8f0e6fdc"
            "aeab1a34d4a6b4b636e070a38bce737")}, body)  # RFC 4231 test case 2

    def test_the_wrong_algorithm_does_not_match(self):
        import pytest

        from kirak.core.webhooks import WebhookRejected
        with pytest.raises(WebhookRejected):
            self._verify({"header": "X-Sig", "algorithm": "hmac-sha256"}, "Jefe",
                         {"X-Sig": "effcdf6ae5eb2fa2d27416d5f184df9c259a7c79"}, b"what do ya want for nothing?")

    STANDARD = {"header": "webhook-signature", "encoding": "base64", "secret_encoding": "base64",
                "secret_prefix": "whsec_", "signed": "{header.webhook-id}.{timestamp}.{body}",
                "parts": {"signature": "v1", "separator": " ", "delimiter": ","},
                "timestamp": {"header": "webhook-timestamp", "tolerance": 300}}

    def _standard(self, secret, signature, msg_id="msg_p5jXN8AQM9LWM0D4loKWxJek", body=b'{"test": 2432232314}'):
        headers = {"webhook-id": msg_id, "webhook-timestamp": "1614265330", "webhook-signature": signature}
        self._verify(self.STANDARD, secret, headers, body, now=1614265330)

    def test_the_standard_webhooks_example_verifies(self):
        # The example in the Standard Webhooks spec.
        self._standard("whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw", "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE=")
        # Several signatures (a secret being rotated): any may match.
        self._standard("whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw",
                       "v1,AAAA v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE=")

    def test_a_changed_id_or_secret_is_refused(self):
        import pytest

        from kirak.core.webhooks import WebhookRejected
        good = "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="
        with pytest.raises(WebhookRejected):
            self._standard("whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw", good, msg_id="msg_other")
        with pytest.raises(WebhookRejected):
            self._standard("whsec_not-base64!", good)

    def test_a_missing_signed_header_is_refused(self):
        import pytest

        from kirak.core.webhooks import WebhookRejected
        with pytest.raises(WebhookRejected):
            self._verify(self.STANDARD, "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw",
                         {"webhook-timestamp": "1614265330", "webhook-signature": "v1,x"}, now=1614265330)

    def test_the_schema_and_the_scheme_refuse_what_cannot_be_checked(self):
        import pytest

        from kirak.core.webhooks import scheme_from_config
        assert _codes(_profile(webhooks={"signature": self.STANDARD})) == []
        assert _codes(_profile(webhooks={"signature": {"header": "X", "algorithm": "hmac-md5"}})) == [
            "integration_profile_invalid"]
        assert _codes(_profile(webhooks={"signature": {"kind": "token", "header": "X",
                                                       "secret_encoding": "base64"}})) == [
            "integration_profile_invalid"]
        with pytest.raises(ValueError):
            scheme_from_config({"header": "X", "secret_prefix": "whsec_"})
        with pytest.raises(ValueError):
            scheme_from_config({"header": "X", "parts": {"signature": "v1", "separator": ",", "delimiter": ","}})


class TestAccountLabelTemplates:
    """A label made of several fields ("{first_name} {last_name}")."""

    def test_a_template_joins_fields_and_leaves_out_missing_ones(self):
        from kirak.integrations.tokens import label_of
        data = {"first_name": "Jane", "last_name": "Doe", "org": {"name": "Acme"}}
        assert label_of(data, "{first_name} {last_name} ({org.name})") == "Jane Doe (Acme)"
        assert label_of({"first_name": "Jane"}, "{first_name} {last_name}") == "Jane"
        assert label_of({}, "{first_name} {last_name}") is None
        assert label_of({"email": "a@x.example"}, "email") == "a@x.example"
        assert label_of({"id": 7}, "id") == "7"

    def test_the_schema_takes_a_path_or_a_template(self):
        account = {"from": "token", "id": "user.id"}
        for label in ("email", "{first_name} {last_name}", "{user.name} <{user.email}>"):
            assert _codes(_profile(account={**account, "label": label})) == []
        for label in ("{first_name", "{bad key}", "name}", ""):
            assert _codes(_profile(account={**account, "label": label})) == ["integration_profile_invalid"]

    async def test_the_connect_saves_the_label(self, env, provider, user_context, monkeypatch):
        import json

        profile = _profile(account={"from": "token", "id": "user.id", "label": "{user.first} {user.last}"})
        (env / "integrations").mkdir(exist_ok=True)
        (env / "integrations" / "acme.json").write_text(json.dumps(profile), encoding="utf-8")
        (env / "kirak.json").write_text("{}", encoding="utf-8")
        monkeypatch.setenv("KIRAK_INTEGRATION_ACME_CLIENT_SECRET", "s")
        module = make_module(env, {"acme": {"type": "oauth2", "profile": "acme", "client_id": "c"}},
                             path=str(env / "kirak.json"))
        provider.answers["/token"] = (200, {"access_token": "t", "user": {"id": 9, "first": "Jane", "last": "Doe"}})
        opened = await open_link(module, await start(module, name="acme"), name="acme")
        await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name="acme")
        row = module._kirak.rows("integration_connections")[0]
        assert (row["account_id"], row["account_label"]) == ("9", "Jane Doe")


class TestHandshakeSchema:
    """Handshake fields per kind; match is an object, as the code reads it."""

    SIG = {"header": "X-Sig"}

    def test_each_kind_needs_its_fields(self):
        good = [{"kind": "query", "param": "challenge"},
                {"kind": "body", "match": {"type": "url_verification"}, "answer": "challenge"},
                {"kind": "hmac", "match": {"event": "endpoint.url_validation"}, "value": "payload.plainToken",
                 "echo": "plainToken", "hmac": "encryptedToken"}]
        for handshake in good:
            assert _codes(_profile(webhooks={"signature": self.SIG, "handshake": handshake})) == []
        bad = [{"kind": "query"},
               {"kind": "body", "match": "url_verification", "answer": "challenge"},
               {"kind": "hmac", "match": {"event": "x"}, "value": "payload.plainToken", "echo": "plainToken"}]
        for handshake in bad:
            assert _codes(_profile(webhooks={"signature": self.SIG, "handshake": handshake})) == [
                "integration_profile_invalid"]

    def test_the_hmac_kind_is_never_answered_before_the_signature(self):
        from kirak.core.webhooks import answer_handshake, answer_signed_handshake
        handshake = {"kind": "hmac", "match": {"event": "v"}, "value": "payload.t", "echo": "t", "hmac": "h"}
        assert answer_handshake(handshake, query={}, body=b'{"event": "v", "payload": {"t": "x"}}') is None
        assert answer_signed_handshake(handshake, secret="s", data={"event": "other", "payload": {"t": "x"}}) is None
        assert answer_signed_handshake(handshake, secret="s", data={"event": "v", "payload": {}}) is None
        answer = answer_signed_handshake({**handshake, "encoding": "base64"}, secret="s",
                                         data={"event": "v", "payload": {"t": "x"}})
        assert set(answer) == {"t", "h"} and answer["t"] == "x" and answer["h"].endswith("=")


class TestListFilterPaths:
    """A path step that picks a list item by a field (Docusign's is_default account)."""

    DATA = {"accounts": [{"id": "a", "is_default": False, "rank": 1, "owner": None},
                         {"id": "b", "is_default": True, "rank": 2, "role": "admin"}]}

    def test_a_filter_step_picks_the_first_match(self):
        from kirak.integrations.tokens import dotted
        assert dotted(self.DATA, "accounts[is_default=true].id") == "b"
        assert dotted(self.DATA, "accounts[rank=1].id") == "a"
        assert dotted(self.DATA, "accounts[role=admin].id") == "b"
        assert dotted(self.DATA, "accounts[owner=null].id") == "a"

    def test_no_match_or_no_list_is_none(self):
        from kirak.integrations.tokens import dotted
        assert dotted(self.DATA, "accounts[rank=3].id") is None
        assert dotted(self.DATA, "accounts[missing=x].id") is None
        assert dotted({"accounts": {"id": "x"}}, "accounts[id=x].id") is None
        assert dotted(self.DATA, "accounts.1.id") == "b"

    def test_labels_and_the_schema_take_filters(self):
        from kirak.integrations.tokens import label_of
        assert label_of(self.DATA, "{accounts[is_default=true].id} ({accounts[rank=1].id})") == "b (a)"
        account = {"from": "token", "id": "accounts[is_default=true].id", "label": "{accounts[rank=1].id}"}
        assert _codes(_profile(account=account)) == []
        for bad in ("accounts[is_default].id", "accounts[a=b.c].id", "accounts[=x].id"):
            assert _codes(_profile(account={**account, "id": bad})) == ["integration_profile_invalid"]


class TestCallbackTokenHost:
    """A token URL may use a connection value from the callback or the connect call; when that value
    is the whole host, its pattern must list the allowed values."""

    CALLBACK = {"from": "callback", "key": "accounts-server",
                "pattern": "^https://accounts\\.acme\\.(com|eu)$"}

    def _with(self, spec, token_url="{connection.server}/token", **auth):
        return _profile(auth={**BASE["auth"], "token_url": token_url, **auth}, connection={"server": spec})

    def test_a_listed_callback_host_is_accepted(self):
        assert _codes(self._with(self.CALLBACK)) == []

    def test_an_open_pattern_is_refused(self):
        from kirak.integrations.profile_files import PROFILE_TOKEN_HOST_OPEN
        for pattern in ("^https://[a-z]+\\.acme\\.com$", "^https://accounts.acme.com$", "^https://.*$"):
            assert _codes(self._with({**self.CALLBACK, "pattern": pattern})) == [PROFILE_TOKEN_HOST_OPEN]

    def test_a_value_read_with_the_token_is_too_late(self):
        from kirak.integrations.profile_files import PROFILE_CONNECTION_TOO_EARLY
        late = {"from": "token", "path": "server", "pattern": "^https://accounts\\.acme\\.com$"}
        assert _codes(self._with(late)) == [PROFILE_CONNECTION_TOO_EARLY]
        auth_url = "{connection.server}/authorize"
        assert PROFILE_CONNECTION_TOO_EARLY in _codes(self._with(self.CALLBACK, authorize_url=auth_url))

    def test_a_fixed_domain_after_the_value_needs_no_list(self):
        connect = {"connect": {"shop": {"description": "Shop", "pattern": "^[a-z]+$"}}}
        auth = {**BASE["auth"], "token_url": "https://{connect.shop}.acme.example/token",
                "refresh_url": "https://acme.example/token"}
        assert _codes(_profile(auth=auth, **connect)) == []


class TestRefreshTokenExpiry:
    """When a refresh token lapses, from the token response or the profile, stored and reported."""

    def test_the_lifetime_comes_from_the_response_or_the_profile(self):
        from kirak.integrations.tokens import parse_token_response, refresh_expires_at, utc_now
        days = lambda when: round((when - utc_now()).total_seconds() / 86400)  # noqa: E731
        sent = parse_token_response({"access_token": "a", "refresh_token": "r",
                                     "refresh_token_expires_in": 86400 * 7}, "access_token")
        assert days(refresh_expires_at(sent, 60)) == 7  # the response wins over the profile
        intuit = parse_token_response({"access_token": "a", "refresh_token": "r",
                                       "x_refresh_token_expires_in": 86400 * 100}, "access_token",
                                      {"refresh_expires_in_path": "x_refresh_token_expires_in"})
        assert days(refresh_expires_at(intuit, None)) == 100
        plain = parse_token_response({"access_token": "a", "refresh_token": "r"}, "access_token")
        assert days(refresh_expires_at(plain, 60)) == 60 and refresh_expires_at(plain, None) is None
        no_refresh = parse_token_response({"access_token": "a", "refresh_token_expires_in": 0}, "access_token")
        assert no_refresh.refresh_expires_in is None and refresh_expires_at(no_refresh, 60) is None

    def _module(self, env, monkeypatch, **auth):
        import json

        profile = _profile(auth={**BASE["auth"], **auth})
        (env / "integrations").mkdir(exist_ok=True)
        (env / "integrations" / "acme.json").write_text(json.dumps(profile), encoding="utf-8")
        (env / "kirak.json").write_text("{}", encoding="utf-8")
        monkeypatch.setenv("KIRAK_INTEGRATION_ACME_CLIENT_SECRET", "s")
        return make_module(env, {"acme": {"type": "oauth2", "profile": "acme", "client_id": "c"}},
                           path=str(env / "kirak.json"))

    async def _connect(self, module, provider, answer):
        provider.answers["/token"] = (200, answer)
        opened = await open_link(module, await start(module, name="acme"), name="acme")
        await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name="acme")
        return module._kirak.rows("integration_connections")[0]

    async def test_the_connect_stores_it_and_a_refresh_restarts_it(self, env, provider, user_context, monkeypatch):
        from datetime import timedelta

        from kirak.integrations.tokens import utc_now
        module = self._module(env, monkeypatch, refresh_token_lifetime_days=60)
        row = await self._connect(module, provider, {"access_token": "t1", "refresh_token": "r1",
                                                     "expires_in": 3600})
        assert abs((row["refresh_expires_at"] - utc_now()).days - 60) <= 1
        # Thirty days on, a refresh that returns a refresh token starts the 60 days again.
        row["refresh_expires_at"] = utc_now() + timedelta(days=30)
        row["expires_at"] = utc_now() - timedelta(seconds=10)
        row["refreshed_at"] = utc_now() - timedelta(minutes=5)
        provider.answers["/token"] = (200, {"access_token": "t2", "refresh_token": "r2", "expires_in": 3600})
        provider.answers["/v1/me"] = (200, {})
        await module.get("acme", "/me")
        assert abs((row["refresh_expires_at"] - utc_now()).days - 60) <= 1

    async def test_a_refresh_without_a_refresh_token_keeps_the_date(self, env, provider, user_context,
                                                                     monkeypatch):
        from datetime import timedelta

        from kirak.integrations.tokens import utc_now
        module = self._module(env, monkeypatch, refresh_token_lifetime_days=60)
        row = await self._connect(module, provider, {"access_token": "t1", "refresh_token": "r1",
                                                     "expires_in": 3600})
        kept = utc_now() + timedelta(days=12)
        row.update(refresh_expires_at=kept, expires_at=utc_now() - timedelta(seconds=10),
                   refreshed_at=utc_now() - timedelta(minutes=5))
        provider.answers["/token"] = (200, {"access_token": "t2", "expires_in": 3600})
        provider.answers["/v1/me"] = (200, {})
        await module.get("acme", "/me")
        assert row["refresh_expires_at"] == kept

    async def test_unknown_without_the_profile_or_the_response(self, env, provider, user_context, monkeypatch):
        module = self._module(env, monkeypatch)
        row = await self._connect(module, provider, {"access_token": "t1", "refresh_token": "r1"})
        assert row["refresh_expires_at"] is None

    def test_the_listing_reports_a_connection_that_cannot_refresh(self):
        from datetime import timedelta

        from kirak.integrations.operations.connections import describe
        from kirak.integrations.tokens import utc_now
        now = utc_now()
        base = {"id": 1, "integration": "acme", "status": "active", "scopes": ""}
        lapsed = describe({**base, "expires_at": now - timedelta(hours=1),
                           "refresh_expires_at": now - timedelta(days=1)})
        assert lapsed["status"] == "needs_reauth" and lapsed["refresh_expires_at"]
        # The access token still works until it expires, so the connection is still active.
        working = describe({**base, "expires_at": now + timedelta(minutes=30),
                            "refresh_expires_at": now - timedelta(days=1)})
        assert working["status"] == "active"
        assert describe({**base, "expires_at": now - timedelta(hours=1)})["status"] == "active"
        assert describe({**base, "status": "revoked", "refresh_expires_at": now - timedelta(days=1),
                         "expires_at": now - timedelta(hours=1)})["status"] == "revoked"

    def test_the_schema_and_the_bundled_profiles(self):
        from kirak.integrations.profile_files import packaged_profiles
        assert _codes(_profile(auth={**BASE["auth"], "refresh_token_lifetime_days": 0})) == [
            "integration_profile_invalid"]
        profiles = packaged_profiles()
        assert profiles["xero"]["auth"]["refresh_token_lifetime_days"] == 60
        assert profiles["microsoft"]["auth"]["refresh_token_lifetime_days"] == 90
        assert profiles["quickbooks"]["auth"]["refresh_expires_in_path"] == "x_refresh_token_expires_in"


class TestSites:
    """Every site a token reaches is saved; the default (else the first) is active; set_site switches."""

    TENANTS = [{"tenantId": "11111111-1111-1111-1111-111111111111", "tenantName": "First Ltd"},
               {"tenantId": "22222222-2222-2222-2222-222222222222", "tenantName": "Second Ltd"}]

    async def _xero(self, env, provider, monkeypatch, tenants=None):
        monkeypatch.setenv("KIRAK_INTEGRATION_XERO_CLIENT_SECRET", "xero-secret")
        module = make_module(env, {"xero": {"type": "oauth2", "profile": "xero", "client_id": "x"}})
        provider.answers["/connect/token"] = (200, {"access_token": "xero-token", "token_type": "Bearer",
                                                    "expires_in": 1800, "refresh_token": "xr"})
        provider.answers["/connections"] = (200, tenants if tenants is not None else self.TENANTS)
        provider.answers["/api.xro/2.0/Organisation"] = (200, {"Organisations": []})
        opened = await open_link(module, await start(module, name="xero"), name="xero")
        result = await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name="xero")
        return module, result

    async def test_every_organisation_is_saved_and_the_first_is_active(self, env, provider, user_context,
                                                                       monkeypatch):
        module, result = await self._xero(env, provider, monkeypatch)
        assert result["status"] == "connected", result
        listed = (await module.list_connections({}))["data"]
        connection = listed[0] if isinstance(listed, list) else listed["connections"][0]
        assert connection["site"] == self.TENANTS[0]["tenantId"]
        assert connection["sites"] == [{"id": t["tenantId"], "label": t["tenantName"]} for t in self.TENANTS]
        assert len([r for r in provider.calls if r.url.path == "/connections"]) == 1  # one request lists them

    async def test_switching_moves_the_calls_and_keeps_the_account(self, env, provider, user_context, monkeypatch):
        from kirak.integrations import store
        module, _ = await self._xero(env, provider, monkeypatch)
        row = module._kirak.rows("integration_connections")[0]
        answer = await module.set_site({"integration": "xero", "connection_id": row["id"],
                                        "site": self.TENANTS[1]["tenantId"]})
        assert answer["data"]["site"] == self.TENANTS[1]["tenantId"]
        assert answer["data"]["account_label"] == "Second Ltd"
        assert row["account_id"] == self.TENANTS[0]["tenantId"] and row["version"] == 2
        assert store.read_credentials(row)["access_token"] == "xero-token"  # sealed again for the new values
        provider.calls.clear()
        async with module.client("xero") as api:
            await api.get("/Organisation")
        assert provider.calls[0].headers["xero-tenant-id"] == self.TENANTS[1]["tenantId"]

    async def test_an_unknown_site_or_connection_is_404(self, env, provider, user_context, monkeypatch):
        import pytest

        from kirak.core.exceptions import KirakException
        module, _ = await self._xero(env, provider, monkeypatch)
        row = module._kirak.rows("integration_connections")[0]
        with pytest.raises(KirakException) as missing:
            await module.set_site({"integration": "xero", "connection_id": row["id"], "site": "nope"})
        assert missing.value.code == "INTEGRATION_SITE_NOT_FOUND" and missing.value.status_code == 404
        assert missing.value.details["sites"] == [t["tenantId"] for t in self.TENANTS]
        with pytest.raises(KirakException) as other:
            await module.set_site({"integration": "xero", "connection_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7fffff", "site": "x"})
        assert other.value.code == "INTEGRATION_CONNECTION_NOT_FOUND"

    async def test_a_refresh_writing_meanwhile_is_409(self, env, provider, user_context, monkeypatch):
        import pytest

        from kirak.core.exceptions import KirakException
        from kirak.integrations.operations import connections
        module, _ = await self._xero(env, provider, monkeypatch)
        row = module._kirak.rows("integration_connections")[0]

        async def lost_race(kirak, where, data):
            return 0
        monkeypatch.setattr(connections.store, "update_where", lost_race)
        with pytest.raises(KirakException) as busy:
            await module.set_site({"integration": "xero", "connection_id": row["id"],
                                   "site": self.TENANTS[1]["tenantId"]})
        assert busy.value.code == "INTEGRATION_CONNECTION_BUSY" and busy.value.status_code == 409

    async def test_a_site_whose_values_fail_their_pattern_is_left_out(self, env, provider, user_context,
                                                                      monkeypatch):
        bad = {"tenantId": "not-a-uuid", "tenantName": "Bad"}
        module, result = await self._xero(env, provider, monkeypatch, tenants=[bad, self.TENANTS[1]])
        row = module._kirak.rows("integration_connections")[0]
        assert row["site_id"] == self.TENANTS[1]["tenantId"] and [s["id"] for s in row["sites"]] == [
            self.TENANTS[1]["tenantId"]]
        module2, result2 = await self._xero(env, provider, monkeypatch, tenants=[bad])
        assert result2["status"] != "connected"

    async def test_the_marked_default_is_active(self, env, provider, user_context, monkeypatch):
        import json

        profile = _profile(
            sites={"url": "https://api.acme.example/v1/workspaces", "items_path": "data", "id": "id",
                   "label": "name", "default": "primary"},
            connection={"workspace": {"from": "site", "path": "id", "pattern": "^w[0-9]+$"}},
            api={"base_url": "https://api.acme.example/v1/{connection.workspace}"})
        (env / "integrations").mkdir(exist_ok=True)
        (env / "integrations" / "acme.json").write_text(json.dumps(profile), encoding="utf-8")
        (env / "kirak.json").write_text("{}", encoding="utf-8")
        monkeypatch.setenv("KIRAK_INTEGRATION_ACME_CLIENT_SECRET", "s")
        module = make_module(env, {"acme": {"type": "oauth2", "profile": "acme", "client_id": "c"}},
                             path=str(env / "kirak.json"))
        provider.answers["/token"] = (200, {"access_token": "t", "token_type": "bearer"})
        provider.answers["/v1/workspaces"] = (200, {"data": [{"id": "w1", "name": "One", "primary": False},
                                                             {"id": "w2", "name": "Two", "primary": True}]})
        opened = await open_link(module, await start(module, name="acme"), name="acme")
        result = await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name="acme")
        assert result["status"] == "connected", result
        row = module._kirak.rows("integration_connections")[0]
        assert row["site_id"] == "w2" and row["connection_values"] == {"workspace": "w2"}

    def test_the_profile_checks(self):
        from kirak.integrations.profile_files import PROFILE_HOST_NOT_ALLOWED, PROFILE_SITES_MISSING
        connection = {"workspace": {"from": "site", "path": "id", "pattern": "^w[0-9]+$"}}
        assert _codes(_profile(connection=connection)) == [PROFILE_SITES_MISSING]
        sites = {"url": "https://elsewhere.example/workspaces", "id": "id"}
        assert _codes(_profile(connection=connection, sites=sites)) == [PROFILE_HOST_NOT_ALLOWED]
        assert _codes(_profile(connection=connection, sites={**sites, "url": "https://api.acme.example/w"})) == []


class TestClientCredentials:
    """An oauth2 instance with grant client_credentials has one app token and no user connections."""

    def _module(self, env, monkeypatch, grants=("authorization_code", "client_credentials"), grant="client_credentials"):
        import json

        profile = _profile(auth={**BASE["auth"], "grants": list(grants)},
                           scopes={"default": ["catalog.read"], "known": {"catalog.read": "Read the catalog"}})
        (env / "integrations").mkdir(exist_ok=True)
        (env / "integrations" / "acme.json").write_text(json.dumps(profile), encoding="utf-8")
        (env / "kirak.json").write_text("{}", encoding="utf-8")
        monkeypatch.setenv("KIRAK_INTEGRATION_ACME_CLIENT_SECRET", "s")
        return make_module(env, {"acme": {"type": "oauth2", "profile": "acme", "client_id": "c", "grant": grant}},
                           path=str(env / "kirak.json"))

    def _app_rows(self, module):
        return [row for row in module._kirak.rows("integration_connections") if row.get("user_id") is None]

    async def test_the_app_token_is_fetched_once_and_used_without_a_user(self, env, provider, monkeypatch):
        from urllib.parse import parse_qs
        module = self._module(env, monkeypatch)
        provider.answers["/token"] = (200, {"access_token": "app-1", "token_type": "bearer", "expires_in": 3600})
        provider.answers["/v1/catalog"] = (200, {"items": []})
        await module.get("acme", "/catalog")
        await module.get("acme", "/catalog")
        grants = [parse_qs(r.content.decode()) for r in provider.calls if r.url.path == "/token"]
        assert len(grants) == 1 and grants[0]["grant_type"] == ["client_credentials"]
        assert grants[0]["scope"] == ["catalog.read"]
        calls = [r for r in provider.calls if r.url.path == "/v1/catalog"]
        assert all(r.headers["authorization"] == "Bearer app-1" for r in calls) and len(calls) == 2
        rows = self._app_rows(module)
        assert len(rows) == 1 and rows[0]["account_id"] == "" and rows[0]["status"] == "active"

    async def test_an_expiring_app_token_is_renewed_with_a_new_grant(self, env, provider, monkeypatch):
        from datetime import timedelta

        from kirak.integrations.tokens import utc_now
        module = self._module(env, monkeypatch)
        provider.answers["/token"] = (200, {"access_token": "app-1", "token_type": "bearer", "expires_in": 3600})
        provider.answers["/v1/catalog"] = (200, {})
        await module.get("acme", "/catalog")
        row = self._app_rows(module)[0]
        row.update(expires_at=utc_now() - timedelta(seconds=5), refreshed_at=utc_now() - timedelta(minutes=5))
        provider.answers["/token"] = (200, {"access_token": "app-2", "token_type": "bearer", "expires_in": 3600})
        provider.calls.clear()
        await module.get("acme", "/catalog")
        assert [r.url.path for r in provider.calls] == ["/token", "/v1/catalog"]
        assert provider.calls[1].headers["authorization"] == "Bearer app-2" and row["version"] == 2

    async def test_a_401_gets_a_new_app_token_and_the_call_is_retried(self, env, provider, monkeypatch):
        from datetime import timedelta

        from kirak.integrations.tokens import utc_now
        module = self._module(env, monkeypatch)
        provider.answers["/token"] = (200, {"access_token": "app-1", "token_type": "bearer", "expires_in": 3600})
        provider.answers["/v1/catalog"] = (200, {})
        await module.get("acme", "/catalog")
        self._app_rows(module)[0]["refreshed_at"] = utc_now() - timedelta(minutes=5)

        def catalog(request):
            return (200, {}) if request.headers["authorization"] == "Bearer app-2" else (401, {"error": "expired"})
        provider.answers["/v1/catalog"] = (200, catalog)
        provider.answers["/token"] = (200, {"access_token": "app-2", "token_type": "bearer", "expires_in": 3600})
        response = await module.get("acme", "/catalog")
        assert response.status_code == 200
        assert len([r for r in provider.calls if r.url.path == "/token"]) == 2

    async def test_refused_credentials_are_502_and_save_nothing(self, env, provider, monkeypatch):
        import pytest

        from kirak.core.exceptions import KirakException
        module = self._module(env, monkeypatch)
        provider.answers["/token"] = (401, {"error": "invalid_client"})
        with pytest.raises(KirakException) as refused:
            async with module.client("acme"):
                pass
        assert refused.value.code == "INTEGRATION_APP_TOKEN_REFUSED" and refused.value.status_code == 502
        assert refused.value.details["provider_error"] == "invalid_client"
        assert self._app_rows(module) == []

    async def test_users_cannot_connect_or_use_the_proxy(self, env, provider, user_context, monkeypatch):
        import pytest

        from kirak.core.exceptions import KirakException
        module = self._module(env, monkeypatch)
        with pytest.raises(KirakException) as connect:
            await start(module, name="acme")
        assert connect.value.code == "INTEGRATION_APP_GRANT"
        with pytest.raises(KirakException) as proxy:
            await module.proxy("get", {"integration": "acme", "path": "/catalog"})
        assert proxy.value.code == "INTEGRATION_PROXY_NOT_ALLOWED"

    async def test_a_broken_app_row_is_replaced_and_extras_removed(self, env, provider, monkeypatch):
        from kirak.integrations import store
        module = self._module(env, monkeypatch)
        for _ in range(2):
            await store.save(module._kirak, None, {"integration": "acme", "user_id": None, "account_id": "",
                                                   "status": "needs_reauth", "version": 1,
                                                   **store.sealed({"access_token": "old"}, None, "acme", "", {})})
        provider.answers["/token"] = (200, {"access_token": "app-3", "token_type": "bearer", "expires_in": 3600})
        provider.answers["/v1/catalog"] = (200, {})
        await module.get("acme", "/catalog")
        rows = self._app_rows(module)
        assert len(rows) == 1 and rows[0]["status"] == "active" and store.read_credentials(rows[0])["access_token"] == "app-3"

    def test_the_grant_must_be_one_the_profile_supports(self, env, monkeypatch, tmp_path):
        import pytest

        from kirak.core.exceptions import ConfigurationError
        from kirak.validation.integrations import GRANT_UNSUPPORTED, check_integrations
        with pytest.raises(ConfigurationError):
            self._module(env, monkeypatch, grants=("authorization_code",)).instance("acme")
        manifest = {"integrations": {"providers": {"hub": {"profile": "hubspot", "client_id": "h",
                                                           "grant": "client_credentials"}}}}
        codes = [p.code for p in check_integrations(tmp_path, manifest, ["integrations"])]
        assert GRANT_UNSUPPORTED in codes

    async def test_the_credential_check_uses_the_client_credentials_grant(self, env, provider, monkeypatch):
        from urllib.parse import parse_qs
        module = self._module(env, monkeypatch)
        provider.answers["/token"] = (200, {"access_token": "app-1", "token_type": "bearer"})
        result = await module.instance("acme").check()
        sent = parse_qs(next(r for r in provider.calls if r.url.path == "/token").content.decode())
        assert sent["grant_type"] == ["client_credentials"] and result.passed


def _pem(key):
    from cryptography.hazmat.primitives import serialization
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()


class TestPrivateKeyJwt:
    """The client proves itself with a JWT signed by its private key, as a client assertion (RFC 7523) or
    as the client secret itself (Apple)."""

    @staticmethod
    def _ec_key():
        from cryptography.hazmat.primitives.asymmetric import ec
        return ec.generate_private_key(ec.SECP256R1())

    def _instance(self, env, monkeypatch, jwt_spec, key_pem, settings=None, declared=None):
        import json

        profile = _profile(auth={**BASE["auth"], "token_auth": "private_key_jwt", "jwt": jwt_spec,
                                 "revoke_url": "https://acme.example/revoke"},
                           **({"settings": declared} if declared else {}))
        (env / "integrations").mkdir(exist_ok=True)
        (env / "integrations" / "acme.json").write_text(json.dumps(profile), encoding="utf-8")
        (env / "kirak.json").write_text("{}", encoding="utf-8")
        monkeypatch.delenv("KIRAK_INTEGRATION_ACME_CLIENT_SECRET", raising=False)
        if key_pem is None:
            monkeypatch.delenv("KIRAK_INTEGRATION_ACME_PRIVATE_KEY", raising=False)
        else:
            monkeypatch.setenv("KIRAK_INTEGRATION_ACME_PRIVATE_KEY", key_pem)
        cfg = {"type": "oauth2", "profile": "acme", "client_id": "app-123"}
        if settings:
            cfg["settings"] = settings
        return make_module(env, {"acme": cfg}, path=str(env / "kirak.json")).instance("acme")

    async def test_a_client_assertion_is_signed_for_each_request(self, env, provider, monkeypatch):
        import jwt
        from urllib.parse import parse_qs
        key = self._ec_key()
        acme = self._instance(env, monkeypatch, {"algorithm": "ES256"}, _pem(key))
        provider.answers["/token"] = (200, {"access_token": "t", "token_type": "bearer"})
        await acme.token_post(acme.token_url, {"grant_type": "authorization_code", "code": "c"}, acme.value_sets())
        await acme.token_post(acme.token_url, {"grant_type": "authorization_code", "code": "c"}, acme.value_sets())
        forms = [parse_qs(r.content.decode()) for r in provider.calls if r.url.path == "/token"]
        assert "client_secret" not in forms[0] and "authorization" not in provider.calls[0].headers
        assert forms[0]["client_assertion_type"] == ["urn:ietf:params:oauth:client-assertion-type:jwt-bearer"]
        claims = [jwt.decode(f["client_assertion"][0], key.public_key(), algorithms=["ES256"],
                             audience="https://acme.example/token") for f in forms]
        assert claims[0]["iss"] == claims[0]["sub"] == "app-123" and claims[0]["exp"] - claims[0]["iat"] == 300
        assert claims[0]["jti"] != claims[1]["jti"]

    async def test_apple_style_the_jwt_is_the_client_secret_and_is_reused(self, env, provider, monkeypatch):
        import jwt
        from urllib.parse import parse_qs
        key = self._ec_key()
        spec = {"as": "client_secret", "algorithm": "ES256", "lifetime": 86400,
                "claims": {"iss": "{settings.team_id}", "sub": "{client_id}", "aud": "https://appleid.apple.com"},
                "header": {"kid": "{settings.key_id}"}}
        declared = {"team_id": {"description": "Team", "pattern": "^[A-Z0-9]{10}$"},
                    "key_id": {"description": "Key", "pattern": "^[A-Z0-9]{10}$"}}
        acme = self._instance(env, monkeypatch, spec, _pem(key), {"team_id": "TEAM123456", "key_id": "KEY1234567"},
                              declared)
        provider.answers["/token"] = (200, {"access_token": "t", "token_type": "bearer"})
        for _ in range(2):
            await acme.token_post(acme.token_url, {"grant_type": "refresh_token", "refresh_token": "r"},
                                  acme.value_sets())
        secrets_sent = [parse_qs(r.content.decode())["client_secret"][0] for r in provider.calls]
        assert secrets_sent[0] == secrets_sent[1]  # signed once, reused until near its expiry
        assert jwt.get_unverified_header(secrets_sent[0])["kid"] == "KEY1234567"
        claims = jwt.decode(secrets_sent[0], key.public_key(), algorithms=["ES256"], audience="https://appleid.apple.com")
        assert claims["iss"] == "TEAM123456" and claims["sub"] == "app-123" and "jti" not in claims

    async def test_revoke_and_a_one_line_pem_use_the_jwt_too(self, env, provider, monkeypatch):
        from urllib.parse import parse_qs
        key = self._ec_key()
        one_line = _pem(key).replace("\n", "\\n")
        acme = self._instance(env, monkeypatch, {"algorithm": "ES256"}, one_line)
        provider.answers["/revoke"] = (200, {})
        await acme.revoke("rt", "refresh_token", acme.value_sets())
        form = parse_qs(next(r for r in provider.calls if r.url.path == "/revoke").content.decode())
        assert form["client_assertion"] and form["token"] == ["rt"]

    async def test_the_offline_check_reads_the_key(self, env, provider, monkeypatch):
        from cryptography.hazmat.primitives.asymmetric import rsa
        good = self._instance(env, monkeypatch, {"algorithm": "ES256"}, _pem(self._ec_key()))
        assert (await good.check(live=False)).passed
        missing = self._instance(env, monkeypatch, {"algorithm": "ES256"}, None)
        assert (await missing.check(live=False)).code == "credentials_missing"
        rsa_key = _pem(rsa.generate_private_key(public_exponent=65537, key_size=2048))
        wrong = self._instance(env, monkeypatch, {"algorithm": "ES256"}, rsa_key)
        assert (await wrong.check(live=False)).code == "credentials_malformed"
        assert (await self._instance(env, monkeypatch, {"algorithm": "RS256"}, rsa_key).check(live=False)).passed
        junk = self._instance(env, monkeypatch, {"algorithm": "ES256"}, "not a pem")
        assert (await junk.check(live=False)).code == "credentials_malformed"

    def test_the_schema_and_the_secrets(self, tmp_path):
        import json

        from kirak.integrations.profile_files import oauth2_secrets
        assert _codes(_profile(auth={**BASE["auth"], "token_auth": "private_key_jwt"})) == [
            "integration_profile_invalid"]
        assert _codes(_profile(auth={**BASE["auth"], "token_auth": "private_key_jwt",
                                     "jwt": {"algorithm": "HS256"}})) == ["integration_profile_invalid"]
        profile = _profile(auth={**BASE["auth"], "token_auth": "private_key_jwt", "jwt": {"algorithm": "ES256"}})
        (tmp_path / "integrations").mkdir()
        (tmp_path / "integrations" / "acme.json").write_text(json.dumps(profile), encoding="utf-8")
        specs = oauth2_secrets(tmp_path, {"profile": "acme"})
        assert [(s.name, s.required) for s in specs] == [("private_key", True)]


class TestBatch5Formats:
    """Basic user names, ISO expiry times, public webhook URLs, revoke with a secret header, form
    webhooks and signatures in the body. The provider shapes are in test_profile_batch5.py; these pin the rules."""

    def test_a_signature_comes_from_a_header_or_a_body_path_not_both(self):
        import pytest

        from kirak.core.webhooks import scheme_from_config
        ok = {"signature": {"path": "signature.signature", "signed": "{body.signature.token}"}}
        assert _codes(_profile(webhooks=ok)) == []
        both = {"signature": {"header": "X-Sig", "path": "signature.signature"}}
        assert _codes(_profile(webhooks=both)) == ["integration_profile_invalid"]
        with pytest.raises(ValueError):
            scheme_from_config({"header": "X-Sig", "path": "a.b"})
        with pytest.raises(ValueError):
            scheme_from_config({"path": "a.b", "parts": {"signature": "v1"}})

    def test_a_signature_path_that_is_missing_or_not_json_is_refused(self):
        import pytest

        from kirak.core.webhooks import WebhookRejected, scheme_from_config, verify_signature
        scheme = scheme_from_config({"path": "signature.signature", "signed": "{body.signature.token}"})
        for body in (b'{"signature": {}}', b"not json"):
            with pytest.raises(WebhookRejected):
                verify_signature(scheme, secret="s", headers={}, body=body, method="POST", url="https://x/h")

    def test_form_sorted_orders_by_name_and_keeps_empty_values(self):
        from kirak.core.webhooks import _form_sorted
        assert _form_sorted(b"b=2&a=1&c=&a2=x%20y") == b"a1a2x yb2c"

    def test_paths_may_hold_hyphens(self):
        from kirak.integrations.tokens import dotted
        assert dotted({"event-data": {"event": "delivered"}}, "event-data.event") == "delivered"
        webhooks = {"signature": {"header": "X-Sig"}, "event": {"path": "event-data.event"}}
        assert _codes(_profile(webhooks=webhooks)) == []

    def test_the_public_url_takes_base_urls_host_and_path(self, monkeypatch):
        from starlette.requests import Request

        from kirak.integrations import router

        def request(path, query=b""):
            return Request({"type": "http", "scheme": "http", "server": ("127.0.0.1", 8000), "path": path,
                            "query_string": query, "headers": [], "root_path": ""})
        monkeypatch.setattr(router, "public_base", lambda module: "https://app.example/api")
        assert router._public_url(None, request("/integrations/square/webhooks", b"a=1")) == \
            "https://app.example/api/integrations/square/webhooks?a=1"
        assert router._public_url(None, request("/api/integrations/square/webhooks")) == \
            "https://app.example/api/integrations/square/webhooks"

        def missing(module):
            from kirak.core.exceptions import ConfigurationError
            raise ConfigurationError("no base_url", config_key="base_url")
        monkeypatch.setattr(router, "public_base", missing)
        assert router._public_url(None, request("/w")) == "http://127.0.0.1:8000/w"

    def test_an_iso_expiry_without_a_zone_is_utc(self):
        import time

        from kirak.integrations.tokens import parse_token_response
        later = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() + 3600))
        tokens = parse_token_response({"access_token": "a", "expires_at": later}, "access_token",
                                      {"expires_at_path": "expires_at"})
        assert 3590 <= tokens.expires_in <= 3600

    def test_a_basic_username_needs_a_declared_setting(self):
        auth = {"type": "api_key", "key": {"in": "basic", "username": "{settings.sid}"}}
        profile = _profile(auth=auth)
        assert "integration_profile_placeholder" in _codes(profile)
        profile["settings"] = {"sid": {"description": "SID", "pattern": "^AC[0-9a-f]{32}$"}}
        assert _codes(profile) == []


class TestDeclaredSecrets:
    """PROF-SECRETS: a profile declares, under Kirak's names, exactly the secrets it uses, each with the service's
    own name for it and where to get it. A public client (token_auth none) has no secret."""

    TEXT = {"label": "Client secret", "where": "Acme console > your app > Client secret"}

    def test_a_used_secret_must_be_declared_and_a_declared_one_used(self):
        assert _codes(_profile(secrets={})) == ["integration_profile_secrets"]
        unused = {"client_secret": self.TEXT, "webhook_secret": self.TEXT}
        assert _codes(_profile(secrets=unused)) == ["integration_profile_secrets"]
        assert _codes(_profile(secrets={"client_secret": self.TEXT})) == []

    def test_names_are_kirak_s_and_each_needs_its_text(self):
        assert _codes(_profile(secrets={"client_secret": self.TEXT, "signing_token": self.TEXT})) == [
            "integration_profile_invalid"]
        assert _codes(_profile(secrets={"client_secret": {"label": "Client secret"}})) == [
            "integration_profile_invalid"]
        missing = {key: value for key, value in BASE.items() if key != "secrets"}
        assert _codes(missing) == ["integration_profile_invalid"]

    def test_what_each_fact_uses(self):
        oauth = BASE["auth"]
        assert used_secrets(oauth, None) == ["client_secret"]
        assert used_secrets({**oauth, "token_auth": "none"}, None) == []
        assert used_secrets({**oauth, "token_auth": "none", "call_with": "client_secret"}, None) == ["client_secret"]
        assert used_secrets({**oauth, "token_auth": "none", "revoke_url": "https://acme.example/revoke",
                             "revoke": {"client_auth": "basic"}}, None) == ["client_secret"]
        assert used_secrets({**oauth, "token_auth": "none"}, {"secret": "client_secret"}) == ["client_secret"]
        signed = {"signature": {"header": "X-Sig"}}
        assert used_secrets({"type": "api_key"}, signed) == ["api_key", "webhook_secret"]
        assert used_secrets({"type": "api_key"}, {"signature": {"kind": "public_key", "header": "X-Sig"}}) == [
            "api_key"]

    def test_a_public_client_needs_pkce(self):
        public = {**BASE["auth"], "token_auth": "none"}
        assert _codes(_profile(auth=public)) == []
        assert _codes(_profile(auth={**public, "pkce": False})) == ["integration_profile_secrets"]

    def _instance(self, env, monkeypatch, cfg=None):
        import json

        (env / "integrations").mkdir(exist_ok=True)
        profile = _profile(auth={**BASE["auth"], "token_auth": "none"})
        (env / "integrations" / "acme.json").write_text(json.dumps(profile), encoding="utf-8")
        (env / "kirak.json").write_text("{}", encoding="utf-8")
        monkeypatch.setenv("KIRAK_INTEGRATION_ACME_CLIENT_SECRET", "must-not-be-sent")
        instance = {"type": "oauth2", "profile": "acme", "client_id": "app-123", **(cfg or {})}
        return make_module(env, {"acme": instance}, path=str(env / "kirak.json")).instance("acme")

    async def test_a_public_client_sends_its_id_and_no_secret(self, env, provider, monkeypatch):
        from urllib.parse import parse_qs
        acme = self._instance(env, monkeypatch)
        provider.answers["/token"] = (200, {"access_token": "t", "token_type": "bearer"})
        await acme.token_post(acme.token_url, {"grant_type": "authorization_code", "code": "c"}, acme.value_sets())
        call = next(r for r in provider.calls if r.url.path == "/token")
        form = parse_qs(call.content.decode())
        assert form["client_id"] == ["app-123"] and "client_secret" not in form
        assert "authorization" not in call.headers

    def test_a_public_client_instance_cannot_turn_pkce_off(self, env, provider, monkeypatch):
        import pytest

        from kirak.core.exceptions import ConfigurationError
        with pytest.raises(ConfigurationError, match="needs PKCE"):
            self._instance(env, monkeypatch, {"pkce": False})

    def test_the_instance_reads_no_client_secret_and_shows_the_text(self, tmp_path):
        import json

        from kirak.integrations.profile_files import api_key_secrets, oauth2_secrets
        (tmp_path / "integrations").mkdir()
        public = _profile(auth={**BASE["auth"], "token_auth": "none"})
        (tmp_path / "integrations" / "acme.json").write_text(json.dumps(public), encoding="utf-8")
        assert oauth2_secrets(tmp_path, {"profile": "acme"}) == ()
        # kirak.json's own token_auth wins over the profile's.
        [secret] = oauth2_secrets(tmp_path, {"profile": "acme", "token_auth": "basic"})
        assert secret.name == "client_secret" and secret.label is None
        [secret] = oauth2_secrets(tmp_path, {"profile": "github"})[:1]
        assert secret.label == "Client secret" and secret.where.startswith("GitHub > Settings")
        keyed = _profile(name="keyed", auth={"type": "api_key", "key": {"in": "header", "name": "X-Key"}},
                         webhooks={"signature": {"header": "X-Sig"}},
                         secrets={"api_key": {"label": "Secret key", "where": "Dashboard > API keys"},
                                  "webhook_secret": {"label": "Signing secret", "where": "Dashboard > Webhooks"}})
        (tmp_path / "integrations" / "keyed.json").write_text(json.dumps(keyed), encoding="utf-8")
        key, hook = api_key_secrets(tmp_path, {"profile": "keyed", "key_owner": "app"})
        assert (key.label, hook.label, hook.required) == ("Secret key", "Signing secret", False)
        # key_owner user: each user saves their own key, so only the webhook secret is read.
        assert [s.name for s in api_key_secrets(tmp_path, {"profile": "keyed", "key_owner": "user"})] == [
            "webhook_secret"]

    def test_kirak_env_says_where_to_get_a_missing_secret(self, tmp_path):
        import json

        from kirak.catalog.env import env_requirements
        manifest = {"modules": ["integrations"],
                    "integrations": {"providers": {"gh": {"type": "oauth2", "profile": "github", "client_id": "c"}}}}
        (tmp_path / "kirak.json").write_text(json.dumps(manifest), encoding="utf-8")
        variables, problems = env_requirements(tmp_path, env_names=set())
        secret = next(v for v in variables if v["name"] == "KIRAK_INTEGRATION_GH_CLIENT_SECRET")
        assert secret["label"] == "Client secret" and secret["where"].startswith("GitHub > Settings")
        message = next(p.message for p in problems if "KIRAK_INTEGRATION_GH_CLIENT_SECRET" in p.message)
        assert "The service calls it Client secret; find it at GitHub > Settings" in message


class TestLookupsBeforeTheConnection:
    """What the sites request and the lookups at connect may use before the connection exists."""

    SITES = {"url": "{connection.api_domain}/books/v3/organizations", "items_path": "organizations",
             "id": "organization_id"}

    def _profile(self, source):
        return _profile(sites=self.SITES, api={"base_url": "{connection.api_domain}/books/v3"},
                        connection={"api_domain": {
            "from": source, "path": "api_domain", "pattern": "^https://www\.zohoapis\.(com|eu)$",
            **({"url": "https://acme.example/me"} if source == "request" else {})}})

    def test_a_sites_url_may_use_a_value_from_the_token(self):
        assert _codes(self._profile("token")) == []

    def test_a_sites_url_may_not_use_a_value_read_later(self):
        assert "integration_profile_connection_too_early" in _codes(self._profile("request"))

    def test_a_setting_host_is_allowed_before_the_path_value_is_known(self, env, monkeypatch):
        from types import SimpleNamespace

        from kirak.integrations.instances import api_hosts

        def provider(base_url):
            def fill(template, values):
                from kirak.integrations.profile_rules import fill as rule_fill
                return rule_fill(template, values, {"settings": {"host": {"pattern": "^[a-z.]+$"}},
                                                    "connection": {"portal": {"pattern": "^[0-9]+$"}}})
            return SimpleNamespace(base_url=base_url, allowed_hosts=[], fill=fill)

        values = {"settings": {"host": "projects.zoho.eu"}, "connection": {}}
        assert api_hosts(provider("https://{settings.host}/api/v3/portal/{connection.portal}"), values) == [
            "projects.zoho.eu"]
        assert api_hosts(provider("https://api.acme.example/{connection.portal}"), values) == ["api.acme.example"]
        # A host that is itself a value not known yet gives no host.
        assert api_hosts(provider("https://{connection.portal}.acme.example/v1"), values) == []


class TestSettingsInScopesAndClientCredentialsParams:
    """A scope may name the instance's host from a setting (Dataverse), and a client credentials request
    may send fields of its own (Sage Intacct's username) that the code exchange does not."""

    HOST = {"description": "The environment host.", "pattern": "^[a-z0-9-]{1,63}\\.acme\\.example$"}
    USER = {"description": "The user to act as.", "pattern": "^[a-z0-9_]{1,40}@[a-z0-9_]{1,40}$"}

    def test_a_scope_may_use_a_declared_setting(self):
        profile = _profile(settings={"host": self.HOST}, scopes={"default": ["https://{settings.host}/all"]})
        assert _codes(profile) == []

    def test_a_scope_may_not_use_a_connect_or_connection_value(self):
        from kirak.integrations.profile_files import PROFILE_PLACEHOLDER
        profile = _profile(connection={"host": {"from": "callback", "key": "host", "pattern": "^[a-z]{1,9}$"}},
                           scopes={"default": ["https://{connection.host}/all"]})
        assert PROFILE_PLACEHOLDER in _codes(profile)

    def test_a_scope_setting_must_be_declared(self):
        from kirak.integrations.profile_files import PROFILE_PLACEHOLDER
        assert PROFILE_PLACEHOLDER in _codes(_profile(scopes={"default": ["https://{settings.host}/all"]}))

    def test_client_credentials_params_use_settings_only(self):
        from kirak.integrations.profile_files import PROFILE_PLACEHOLDER
        auth = {**BASE["auth"], "grants": ["client_credentials"],
                "client_credentials_params": {"username": "{settings.user}"}}
        assert _codes(_profile(auth=auth, settings={"user": self.USER})) == []
        auth = {**auth, "client_credentials_params": {"username": "{connect.user}"}}
        assert PROFILE_PLACEHOLDER in _codes(_profile(auth=auth, connect={"user": self.USER}))

    def _module(self, env, monkeypatch, profile, cfg):
        import json

        from tests.test_integrations.test_connect_flow import make_module
        (env / "integrations").mkdir(exist_ok=True)
        (env / "integrations" / "acme.json").write_text(json.dumps(profile), encoding="utf-8")
        (env / "kirak.json").write_text("{}", encoding="utf-8")
        monkeypatch.setenv("KIRAK_INTEGRATION_ACME_CLIENT_SECRET", "s")
        return make_module(env, {"acme": {"type": "oauth2", "profile": "acme", "client_id": "c", **cfg}},
                           path=str(env / "kirak.json"))

    def test_the_scope_is_filled_from_the_setting(self, env, monkeypatch):
        profile = _profile(settings={"host": self.HOST}, scopes={"default": ["https://{settings.host}/all"],
                                                                 "offline": "offline_access"})
        acme = self._module(env, monkeypatch, profile, {"settings": {"host": "eu.acme.example"}}).instance("acme")
        assert acme.scopes == ["https://eu.acme.example/all", "offline_access"]

    def test_a_scope_setting_that_breaks_its_pattern_is_refused(self, env, monkeypatch):
        import pytest

        from kirak.core.exceptions import ConfigurationError
        profile = _profile(settings={"host": self.HOST}, scopes={"default": ["https://{settings.host}/all"]})
        acme = self._module(env, monkeypatch, profile, {"settings": {"host": "evil.example"}}).instance("acme")
        with pytest.raises(ConfigurationError):
            acme.scopes

    def test_validate_names_a_setting_a_scope_or_client_credentials_field_needs(self, tmp_path):
        import json

        from kirak.validation.integrations import SETTING_MISSING, check_integrations
        auth = {**BASE["auth"], "grants": ["authorization_code", "client_credentials"],
                "client_credentials_params": {"username": "{settings.user}"}}
        profile = _profile(auth=auth, settings={"host": self.HOST, "user": self.USER},
                           scopes={"default": ["https://{settings.host}/all"]})
        (tmp_path / "integrations").mkdir()
        (tmp_path / "integrations" / "acme.json").write_text(json.dumps(profile), encoding="utf-8")

        def missing(cfg):
            manifest = {"integrations": {"providers": {"acme": {"profile": "acme", "client_id": "c", **cfg}}}}
            return sorted(p.path for p in check_integrations(tmp_path, manifest, ["integrations"])
                          if p.code == SETTING_MISSING)

        assert missing({}) == ["integrations.providers.acme.settings.host"]
        assert missing({"scope": "other"}) == []
        assert missing({"scope": "other", "grant": "client_credentials"}) == [
            "integrations.providers.acme.settings.user"]


class TestClientIdParam:
    """A service that names the client id something else (TikTok's client_key, HiBob's app_id): auth.client_id_param
    renames it in the authorize URL and in token request bodies; HTTP Basic is unchanged."""

    def _module(self, env, monkeypatch, auth):
        import json

        from tests.test_integrations.test_connect_flow import make_module
        profile = _profile(auth={**BASE["auth"], **auth})
        (env / "integrations").mkdir(exist_ok=True)
        (env / "integrations" / "acme.json").write_text(json.dumps(profile), encoding="utf-8")
        (env / "kirak.json").write_text("{}", encoding="utf-8")
        monkeypatch.setenv("KIRAK_INTEGRATION_ACME_CLIENT_SECRET", "s")
        return make_module(env, {"acme": {"type": "oauth2", "profile": "acme", "client_id": "c-1"}},
                           path=str(env / "kirak.json"))

    async def test_the_authorize_url_and_the_token_body_use_the_name(self, env, provider, user_context, monkeypatch):
        from urllib.parse import parse_qs

        from tests.test_integrations.test_connect_flow import finish, open_link, query, start
        module = self._module(env, monkeypatch, {"client_id_param": "client_key", "token_auth": "body"})
        provider.answers["/token"] = (200, {"access_token": "t", "token_type": "bearer"})
        opened = await open_link(module, await start(module, name="acme"), name="acme")
        assert query(opened["authorize_url"], "client_key") == "c-1"
        assert "client_id=" not in opened["authorize_url"]
        await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name="acme")
        sent = parse_qs(next(r for r in provider.calls if r.url.path == "/token").content.decode())
        assert sent["client_key"] == ["c-1"] and sent["client_secret"] == ["s"] and "client_id" not in sent

    async def test_basic_client_auth_is_unchanged(self, env, provider, user_context, monkeypatch):
        import base64

        from tests.test_integrations.test_connect_flow import finish, open_link, query, start
        module = self._module(env, monkeypatch, {"client_id_param": "client_key"})
        provider.answers["/token"] = (200, {"access_token": "t", "token_type": "bearer"})
        opened = await open_link(module, await start(module, name="acme"), name="acme")
        await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name="acme")
        sent = next(r for r in provider.calls if r.url.path == "/token")
        assert base64.b64decode(sent.headers["authorization"].split(" ", 1)[1]).decode() == "c-1:s"

    def test_the_name_must_be_a_plain_word(self):
        from kirak.integrations.profile_files import PROFILE_INVALID
        assert PROFILE_INVALID in _codes(_profile(auth={**BASE["auth"], "client_id_param": "client key&x=1"}))


def _acme_module(env, monkeypatch, auth, instance=None, api=None, settings=None, secrets=None):
    """A module with the acme profile changed as given, saved in the project's integrations/ folder."""
    import json

    from tests.test_integrations.test_connect_flow import make_module
    changes = {"auth": {**BASE["auth"], **auth}}
    if api is not None:
        changes["api"] = api
    if settings is not None:
        changes["settings"] = settings
    if secrets is not None:
        changes["secrets"] = secrets
    profile = _profile(**changes)
    (env / "integrations").mkdir(exist_ok=True)
    (env / "integrations" / "acme.json").write_text(json.dumps(profile), encoding="utf-8")
    (env / "kirak.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("KIRAK_INTEGRATION_ACME_CLIENT_SECRET", "s")
    return make_module(env, {"acme": {"type": "oauth2", "profile": "acme", "client_id": "c-1", **(instance or {})}},
                       path=str(env / "kirak.json"))


RUNAME = {"runame": {"description": "The app's RuName.", "pattern": "^[A-Za-z0-9_-]+$"}}


class TestRegisteredRedirectName:
    """A service that takes a registered name as redirect_uri (eBay's RuName): auth.redirect_uri, from settings, goes
    on the authorize URL and the code exchange instead of the callback URL."""

    async def test_the_name_replaces_the_callback_url(self, env, provider, user_context, monkeypatch):
        from urllib.parse import parse_qs

        from tests.test_integrations.test_connect_flow import finish, open_link, query, start
        module = _acme_module(env, monkeypatch, {"redirect_uri": "{settings.runame}"}, settings=RUNAME,
                              instance={"settings": {"runame": "Acme-App-PRD-abc"}})
        provider.answers["/token"] = (200, {"access_token": "t", "token_type": "bearer"})
        opened = await open_link(module, await start(module, name="acme"), name="acme")
        assert query(opened["authorize_url"], "redirect_uri") == "Acme-App-PRD-abc"
        await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name="acme")
        sent = parse_qs(next(r for r in provider.calls if r.url.path == "/token").content.decode())
        assert sent["redirect_uri"] == ["Acme-App-PRD-abc"]

    def test_only_settings_may_fill_it(self):
        from kirak.integrations.profile_files import PROFILE_PLACEHOLDER
        connect = {"site": {"description": "Site.", "pattern": "^[a-z]+$"}}
        profile = _profile(auth={**BASE["auth"], "redirect_uri": "{connect.site}"}, connect=connect)
        assert PROFILE_PLACEHOLDER in _codes(profile)
        assert _codes(_profile(auth={**BASE["auth"], "redirect_uri": "{settings.runame}"}, settings=RUNAME)) == []


class TestSecretAndTimeInHeaders:
    """A service that wants the client id and secret on every call (Etsy's x-api-key) or the request time (Amazon's
    x-amz-date): {client_secret} and {request_time} are filled in api.default_headers only."""

    API = {"base_url": "https://api.acme.example/v1",
           "default_headers": {"x-api-key": "{client_id}:{client_secret}", "x-amz-date": "{request_time}"}}

    def test_the_headers_are_filled(self, env, monkeypatch):
        import re

        from kirak.integrations.instances import instance
        module = _acme_module(env, monkeypatch, {}, api=self.API)
        headers = instance(module, "acme").default_headers(instance(module, "acme").value_sets())
        assert headers["x-api-key"] == "c-1:s"
        assert re.fullmatch(r"\d{8}T\d{6}Z", headers["x-amz-date"])
        assert set(instance(module, "acme").timed_headers({"settings": {}, "client": {"id": "c-1"}})) == {"x-amz-date"}

    async def test_each_call_carries_the_time_of_that_call(self, env, provider, user_context, monkeypatch):
        import re

        from tests.test_integrations.test_connect_flow import finish, open_link, query, start
        module = _acme_module(env, monkeypatch, {}, api=self.API)
        provider.answers["/token"] = (200, {"access_token": "t", "token_type": "bearer"})
        opened = await open_link(module, await start(module, name="acme"), name="acme")
        await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name="acme")
        provider.answers["/v1/items"] = (200, {})
        await module.get("acme", "/items")
        call = next(r for r in provider.calls if r.url.path == "/v1/items")
        assert call.headers["x-api-key"] == "c-1:s" and re.fullmatch(r"\d{8}T\d{6}Z", call.headers["x-amz-date"])

    def test_a_header_with_the_secret_makes_the_profile_use_it(self):
        public = {**BASE["auth"], "token_auth": "none"}
        assert used_secrets(public, None) == []
        assert used_secrets(public, None, api=self.API) == ["client_secret"]
        text = {"label": "Shared secret", "where": "Your apps"}
        assert _codes(_profile(auth=public, api=self.API, secrets={"client_secret": text})) == []
        assert "integration_profile_secrets" in _codes(_profile(auth=public, api=self.API, secrets={}))

    def test_they_are_refused_outside_the_headers(self):
        from kirak.integrations.profile_files import PROFILE_PLACEHOLDER
        for api in ({"base_url": "https://api.acme.example/{client_secret}"},
                    {"base_url": "https://api.acme.example", "default_params": {"t": "{request_time}"}}):
            assert PROFILE_PLACEHOLDER in _codes(_profile(api=api))

    def test_an_api_key_profile_has_no_client_secret(self):
        from kirak.integrations.profile_files import PROFILE_PLACEHOLDER
        profile = _profile(auth={"type": "api_key", "key": {"in": "header", "name": "X-Key"}}, api=self.API,
                           secrets={"api_key": {"label": "Key", "where": "Settings"}})
        assert PROFILE_PLACEHOLDER in _codes(profile)


AMAZON_AUTH = {
    "authorize_url": "https://sellercentral.amazon.com/apps/authorize/consent",
    "authorize_params": {"application_id": "{settings.application_id}"},
    "authorize_omit": ["client_id", "redirect_uri", "response_type"],
    "code_param": "spapi_oauth_code",
    "login_hop": {"next_param": "amazon_callback_uri", "next_hosts": ["amazon.com", "*.amazon.com"],
                  "pass": ["amazon_state", "version"]},
    "scope_param": False,
    "token_auth": "body",
    "pkce": False,
}
APP_ID = {"application_id": {"description": "The app's id.", "pattern": "^amzn1\\.[A-Za-z0-9.-]+$"}}
APP_SETTINGS = {"settings": {"application_id": "amzn1.sellerapps.app.1234"}}


class TestConsentUrlCodeParamAndLoginHop:
    """A consent URL keyed by another id with the standard fields left out, the code in another callback field, and
    a log-in hop between consent and the callback (Amazon SP-API)."""

    async def test_the_consent_url_has_only_the_application_id_and_state(self, env, provider, user_context,
                                                                          monkeypatch):
        from urllib.parse import parse_qs, urlsplit

        from tests.test_integrations.test_connect_flow import open_link, start
        module = _acme_module(env, monkeypatch, AMAZON_AUTH, settings=APP_ID, instance=APP_SETTINGS)
        opened = await open_link(module, await start(module, name="acme"), name="acme")
        sent = parse_qs(urlsplit(opened["authorize_url"]).query)
        assert set(sent) == {"application_id", "state"}
        assert sent["application_id"] == ["amzn1.sellerapps.app.1234"]
        assert opened["hop_cookie"] == sent["state"][0]

    async def test_the_code_is_read_from_the_named_field(self, env, provider, user_context, monkeypatch):
        from urllib.parse import parse_qs

        from tests.test_integrations.test_connect_flow import finish, open_link, query, start
        module = _acme_module(env, monkeypatch, AMAZON_AUTH, settings=APP_ID, instance=APP_SETTINGS)
        provider.answers["/token"] = (200, {"access_token": "t", "refresh_token": "r", "expires_in": 3600})
        opened = await open_link(module, await start(module, name="acme"), name="acme")
        state = query(opened["authorize_url"], "state")
        result = await finish(module, state, opened["state_cookie"], name="acme", code=None,
                              callback={"state": state, "spapi_oauth_code": "amz-code", "selling_partner_id": "A1"})
        assert result["error"] is None
        sent = parse_qs(next(r for r in provider.calls if r.url.path == "/token").content.decode())
        assert sent["code"] == ["amz-code"] and "redirect_uri" in sent

    def _client(self, env, monkeypatch):
        from fastapi import FastAPI
        from fastapi.responses import JSONResponse
        from fastapi.testclient import TestClient

        from kirak.core.exceptions import KirakException
        module = _acme_module(env, monkeypatch, AMAZON_AUTH, settings=APP_ID, instance=APP_SETTINGS)
        app = FastAPI()

        @app.exception_handler(KirakException)
        async def problem(request, exc):
            return JSONResponse({"error": exc.code}, status_code=exc.status_code)

        app.include_router(module.router(), prefix="/integrations")
        return TestClient(app, base_url="https://kirak.example"), module

    async def _opened(self, test_client, module):
        from tests.test_integrations.test_connect_flow import query, start
        ticket = await start(module, name="acme")
        opened = test_client.get(f"/integrations/acme/connect?ticket={ticket}", follow_redirects=False)
        return query(opened.headers["location"], "state")

    async def test_the_hop_sends_the_browser_back_with_the_state(self, env, provider, user_context, monkeypatch):
        from urllib.parse import parse_qs, urlsplit
        test_client, module = self._client(env, monkeypatch)
        state = await self._opened(test_client, module)
        back = "https://amazon.com/apps/authorize/confirm/amzn1.sellerapps.app.1234"
        hop = test_client.get("/integrations/acme/callback/login", params={
            "amazon_callback_uri": back, "amazon_state": "amz-state", "selling_partner_id": "A1"},
            follow_redirects=False)
        assert hop.status_code == 302 and hop.headers["referrer-policy"] == "no-referrer"
        target = urlsplit(hop.headers["location"])
        assert f"{target.scheme}://{target.netloc}{target.path}" == back
        assert parse_qs(target.query) == {"amazon_state": ["amz-state"], "state": [state],
                                          "redirect_uri": ["https://kirak.example/integrations/acme/callback"]}

    async def test_the_hop_refuses_another_host_and_another_browser(self, env, provider, user_context, monkeypatch):
        test_client, module = self._client(env, monkeypatch)
        await self._opened(test_client, module)
        evil = test_client.get("/integrations/acme/callback/login", params={
            "amazon_callback_uri": "https://evil.example/x", "amazon_state": "a"}, follow_redirects=False)
        assert evil.status_code == 400
        plain = test_client.get("/integrations/acme/callback/login", params={
            "amazon_callback_uri": "http://amazon.com/x", "amazon_state": "a"}, follow_redirects=False)
        assert plain.status_code == 400
        test_client.cookies.clear()
        other = test_client.get("/integrations/acme/callback/login", params={
            "amazon_callback_uri": "https://amazon.com/x", "amazon_state": "a"}, follow_redirects=False)
        assert other.status_code == 400 and other.json() == {"error": "INTEGRATION_STATE_INVALID"}

    def test_the_hop_hosts_may_not_allow_every_host(self):
        from kirak.integrations.profile_files import PROFILE_PLACEHOLDER
        auth = {**BASE["auth"], "login_hop": {"next_param": "back", "next_hosts": ["*"]}}
        assert PROFILE_PLACEHOLDER in _codes(_profile(auth=auth))

    def test_authorize_params_take_settings_only(self):
        from kirak.integrations.profile_files import PROFILE_PLACEHOLDER
        connect = {"site": {"description": "Site.", "pattern": "^[a-z]+$"}}
        auth = {**BASE["auth"], "authorize_params": {"site": "{connect.site}"}}
        assert PROFILE_PLACEHOLDER in _codes(_profile(auth=auth, connect=connect))


class TestWebhookEvents:
    """webhooks.events lists the service's events with the shape of each body."""

    EVENT = {"summary": "An invoice was paid", "schema": {"type": "object"},
             "source": {"kind": "docs", "url": "https://docs.acme.example/webhooks", "checked": "2026-12-21"}}

    def _with(self, event):
        return _profile(webhooks={"signature": {"header": "X-Acme-Signature"}, "event": {"path": "type"},
                                  "events_complete": True, "events": {"invoice.paid": event}})

    def test_a_listed_event_is_valid_with_or_without_its_body(self):
        assert _codes(self._with(self.EVENT)) == []
        assert _codes(self._with({k: v for k, v in self.EVENT.items() if k != "schema"})) == []

    def test_an_event_names_where_its_shape_comes_from(self):
        assert _codes(self._with({k: v for k, v in self.EVENT.items() if k != "source"}))

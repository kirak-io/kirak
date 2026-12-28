# SPDX-License-Identifier: Apache-2.0
"""Sign-in to MCP servers with OAuth, over HTTP against a running app (kirak/auth/oauth_server)."""
import hashlib
import json
import os
import time

import pytest
from cryptography.fernet import Fernet

pytest.importorskip("mcp.server.mcpserver")

from fastapi.testclient import TestClient  # noqa: E402

from kirak.core.context import as_system  # noqa: E402
from kirak.core.exceptions import ConfigurationError  # noqa: E402
from kirak.core.utils.ids import uuid7  # noqa: E402
from kirak.validation.manifest import check_manifest, check_manifest_basic  # noqa: E402
from tests.test_auth.oauth_app import (  # noqa: E402
    ALICE, BASE_URL, BOB, CHALLENGE, PASSWORD, REDIRECT, Flow, bearer, build_app, challenge_params, params_of, sql,
)


@pytest.fixture
def start(tmp_path, monkeypatch):
    """start(oauth settings, **kirak.json) -> a Flow on a running app."""
    clients = []

    def run(oauth=None, **manifest):
        manifest.setdefault("rate_limit", {"enabled": False})
        http = TestClient(build_app(tmp_path, monkeypatch, oauth, **manifest), base_url=BASE_URL)
        http.__enter__()
        clients.append(http)
        flow = Flow(http)
        flow.sql = lambda statement, *params: sql(tmp_path, statement, *params)
        return flow

    yield run
    for http in clients:
        http.__exit__(None, None, None)


@pytest.fixture
def flow(start):
    return start()


class TestDiscovery:
    def test_a_401_names_the_metadata_and_the_scope(self, flow):
        answer = flow.http.post("/mcp/support/", json={})
        assert answer.status_code == 401
        challenge = challenge_params(answer)
        assert challenge == {"resource_metadata": f"{BASE_URL}/.well-known/oauth-protected-resource/mcp/support/",
                             "scope": "mcp:support"}
        assert flow.http.get(challenge["resource_metadata"]).json()["resource"] == f"{BASE_URL}/mcp/support/"

    def test_a_bad_token_is_reported_as_invalid(self, flow):
        assert challenge_params(flow.call("nonsense"))["error"] == "invalid_token"

    @pytest.mark.parametrize("slash", ["", "/"])
    def test_resource_metadata(self, flow, slash):
        answer = flow.http.get(f"/.well-known/oauth-protected-resource/mcp/support{slash}", follow_redirects=False)
        assert answer.json() == {
            "resource": f"{BASE_URL}/mcp/support/", "resource_name": "Order lookups",
            "authorization_servers": [BASE_URL], "scopes_supported": ["mcp:support"],
            "bearer_methods_supported": ["header"],
        }

    def test_server_metadata(self, flow):
        metadata = flow.http.get("/.well-known/oauth-authorization-server").json()
        assert metadata["issuer"] == BASE_URL
        assert metadata["registration_endpoint"] == f"{BASE_URL}/oauth/register"
        assert metadata["code_challenge_methods_supported"] == ["S256"]
        assert metadata["token_endpoint_auth_methods_supported"] == ["none"]
        assert metadata["client_id_metadata_document_supported"] is True
        assert metadata["authorization_response_iss_parameter_supported"] is True

    def test_nothing_is_served_when_it_is_off(self, start):
        flow = start({"enabled": False})
        assert flow.http.get("/.well-known/oauth-authorization-server").status_code == 404
        assert flow.http.post("/oauth/register", json={}).status_code in (404, 405)
        assert flow.http.post("/mcp/support/", json={}).headers["www-authenticate"] == "Bearer"


class TestRegistration:
    def test_a_client_registers_itself(self, flow):
        answer = flow.register(client_name="My" + chr(0x202E) + " Tool" + chr(10), client_uri="https://tool.example",
                               token_endpoint_auth_method="client_secret_post")
        body = answer.json()
        assert answer.status_code == 201
        assert body["client_name"] == "My Tool" and body["client_uri"] == "https://tool.example"
        assert body["token_endpoint_auth_method"] == "none" and "client_secret" not in body

    @pytest.mark.parametrize("uris", [
        [], None, "https://a.example", ["http://evil.example/cb"], ["javascript://%0aalert(1)"],
        ["https://a.example/#x"], ["data:text/html,hi"], ["https://user:pw@a.example/cb"], ["https://*.example/cb"],
        ["//a.example/cb"], [7],
    ])
    def test_redirect_uris_that_are_refused(self, flow, uris):
        answer = flow.register(redirect_uris=uris)
        assert (answer.status_code, answer.json()["error"]) == (400, "invalid_redirect_uri")

    @pytest.mark.parametrize("uri", ["http://127.0.0.1:3000/cb", "http://[::1]/cb", "com.example.app:/oauth",
                                     "cursor://anysphere.cursor-mcp/oauth/callback"])
    def test_desktop_redirect_uris_are_accepted(self, flow, uri):
        assert flow.register(redirect_uris=[uri]).status_code == 201

    def test_closed_registration(self, start):
        flow = start({"registration": "closed"})
        metadata = flow.http.get("/.well-known/oauth-authorization-server").json()
        assert "registration_endpoint" not in metadata
        assert metadata["client_id_metadata_document_supported"] is False
        assert flow.register().status_code == 403
        flow.client_id = "https://client.example.net/client.json"
        assert flow.authorize().status_code == 400

    def test_closed_registration_takes_only_clients_an_admin_added(self, start):
        flow = start({"registration": "closed"})
        flow.client_id = "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"
        flow.sql("INSERT INTO auth_oauth_clients (id, name, redirect_uris, registered_by) VALUES (?, 'Old', ?, 'self')",
                 flow.client_id, f'["{REDIRECT}"]')
        assert flow.authorize().status_code == 400
        flow.sql("UPDATE auth_oauth_clients SET registered_by = 'admin'")
        assert flow.authorize().status_code == 302

    def test_unused_clients_are_deleted_after_30_days(self, flow):
        unused, used = (flow.register().json()["client_id"] for _ in range(2))
        flow.sql("UPDATE auth_oauth_clients SET created_at = '2020-01-01 00:00:00'")
        flow.sql("UPDATE auth_oauth_clients SET last_used_at = '2020-01-02 00:00:00' WHERE id = ?", used)
        new = flow.register().json()["client_id"]
        left = {row[0] for row in flow.sql("SELECT id FROM auth_oauth_clients")}
        assert left == {used, new} and unused not in left

    def test_registration_is_rate_limited(self, start):
        flow = start(rate_limit={"enabled": True})
        assert 429 in [flow.register().status_code for _ in range(31)]


class TestAuthorize:
    def test_the_browser_goes_to_the_sign_in_page(self, flow):
        assert flow.authorize().headers["location"].startswith(f"{BASE_URL}/oauth/sign-in?oauth_request=")

    def test_the_apps_own_page_keeps_its_query(self, start):
        flow = start({"login_page_url": "https://ui.example.com/connect?lang=en"})
        params = params_of(flow.authorize().headers["location"])
        assert params["lang"] == "en" and params["oauth_request"]
        assert flow.http.get("/oauth/sign-in").status_code == 404

    @pytest.mark.parametrize("changes", [
        {"client_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}, {"client_id": "nope"}, {"client_id": None},
        {"redirect_uri": "https://evil.example/cb"}, {"redirect_uri": REDIRECT + "/x"}, {"redirect_uri": None},
    ])
    def test_an_untrusted_redirect_is_shown_not_followed(self, flow, changes):
        answer = flow.authorize(**changes)
        assert answer.status_code == 400 and "location" not in answer.headers
        assert "text/html" in answer.headers["content-type"]

    @pytest.mark.parametrize("changes, error", [
        ({"response_type": "token"}, "unsupported_response_type"),
        ({"code_challenge": None}, "invalid_request"),
        ({"code_challenge_method": "plain"}, "invalid_request"),
        ({"code_challenge_method": None}, "invalid_request"),
        ({"resource": f"{BASE_URL}/mcp/other/"}, "invalid_target"),
        ({"resource": "https://evil.example/mcp/support/"}, "invalid_target"),
        ({"resource": None}, "invalid_target"),
    ])
    def test_other_errors_go_back_to_the_client(self, flow, changes, error):
        location = flow.authorize(**changes).headers["location"]
        params = params_of(location)
        assert location.startswith(REDIRECT)
        assert (params["error"], params["state"], params["iss"]) == (error, "s t", BASE_URL)

    @pytest.mark.parametrize("changes", [
        {"resource": f"{BASE_URL}/mcp/support"}, {"resource": "HTTPS://APP.example.com/mcp/support/"},
        {"resource": None, "scope": "mcp:support offline_access"},
    ])
    def test_ways_to_name_the_server(self, flow, changes):
        assert flow.request_id(**changes)

    def test_a_loopback_redirect_matches_on_any_port(self, flow):
        flow.client_id = flow.register(redirect_uris=["http://127.0.0.1:1/cb"]).json()["client_id"]
        assert flow.authorize(redirect_uri="http://127.0.0.1:50123/cb").status_code == 302
        for other in ("http://127.0.0.1:1/other", "http://localhost:1/cb", "https://127.0.0.1:1/cb"):
            assert flow.authorize(redirect_uri=other).status_code == 400

    def test_a_repeated_parameter_is_refused(self, flow):
        answer = flow.http.get("/oauth/authorize?client_id=x&client_id=y", follow_redirects=False)
        assert answer.status_code == 400


class TestConsent:
    def test_what_the_page_is_told(self, flow):
        data = flow.http.get("/oauth/authorize/request", params={"oauth_request": flow.request_id()}).json()["data"]
        assert data == {
            "client": {"name": "Helper", "uri": None, "verified_host": None}, "redirect_host": "client.example.net",
            "redirect_is_local": False, "server": {"name": "support", "description": "Order lookups"},
            "scope": "mcp:support",
        }

    def test_an_expired_or_foreign_request(self, flow, monkeypatch):
        request_id = flow.request_id()
        for value in ("x", flow.code()):
            answer = flow.http.get("/oauth/authorize/request", params={"oauth_request": value})
            assert answer.status_code == 400
        from kirak.auth.oauth_server import sealed
        monkeypatch.setitem(sealed.TTL_SECONDS, sealed.REQUEST, -1)
        assert flow.decide(request_id).status_code == 400

    def test_deny(self, flow):
        params = params_of(flow.decide(flow.request_id(), approve=False).json()["data"]["redirect"])
        assert (params["error"], params["state"], params["iss"]) == ("access_denied", "s t", BASE_URL)

    def test_a_request_is_answered_once(self, flow):
        request_id = flow.request_id()
        assert flow.decide(request_id).status_code == 200
        assert flow.decide(request_id).status_code == 400

    def test_it_needs_a_signed_in_session(self, flow):
        request_id = flow.request_id()
        body = {"oauth_request": request_id, "approve": True}
        assert flow.http.post("/oauth/authorize/decision", json=body).status_code == 401
        session = flow.login()["accessToken"]
        key = flow.http.post("/auth/api-keys/create", json={}, headers=bearer(session)).json()["data"]["api_key"]
        assert flow.decide(request_id, token=key).status_code == 401
        assert flow.decide(request_id, token=flow.connect()["access_token"]).status_code == 401
        assert flow.decide(request_id, approve="yes").status_code == 400

    def test_a_user_the_server_refuses_cannot_approve(self, flow):
        flow.use_server("admin_desk")
        answer = flow.decide(flow.request_id())
        assert (answer.status_code, answer.json()["error"]) == (403, "ACCESS_DENIED")


class TestTokens:
    def test_a_connection_works_on_its_server_only(self, flow):
        tokens = flow.connect()
        assert (tokens["token_type"], tokens["scope"], tokens["expires_in"]) == ("Bearer", "mcp:support", 3600)
        answer = flow.call(tokens["access_token"])
        assert answer.status_code == 200, answer.text
        assert flow.call(tokens["access_token"], "admin_desk").status_code == 401
        for path in ("/auth/me", "/auth/api-keys/list", "/auth/connected-apps", "/orders/fetch"):
            assert flow.http.get(path, headers=bearer(tokens["access_token"])).status_code == 401, path
        session = flow.http.post("/auth/refresh-token", json={"refreshToken": tokens["refresh_token"]})
        assert session.status_code == 401
        assert flow.call(tokens["refresh_token"]).status_code == 401

    def test_a_tool_runs_as_the_user(self, flow):
        answer = flow.call(flow.connect()["access_token"], method="tools/call",
                           params={"name": "orders_fetch", "arguments": {}})
        assert answer.json()["result"].get("isError") is not True, answer.text

    def test_session_tokens_still_work(self, flow):
        assert flow.call(flow.login()["accessToken"]).status_code == 200

    @pytest.mark.parametrize("changes", [
        {"code_verifier": "w" * 64}, {"code_verifier": None}, {"client_id": "other"},
        {"redirect_uri": "https://client.example.net/other"}, {"redirect_uri": None},
    ])
    def test_a_code_needs_what_it_was_made_for(self, flow, changes):
        code = flow.code()
        assert flow.exchange(code, **changes).json()["error"] == "invalid_grant"
        assert flow.exchange(code).json()["error"] == "invalid_grant"  # spent by the attempt

    def test_a_code_for_another_resource(self, flow):
        answer = flow.exchange(flow.code(), resource=f"{BASE_URL}/mcp/admin_desk/")
        assert answer.json()["error"] == "invalid_target"

    def test_a_code_used_twice_ends_the_connection(self, flow):
        code = flow.code()
        tokens = flow.exchange(code).json()
        assert flow.exchange(code).json()["error"] == "invalid_grant"
        assert flow.call(tokens["access_token"]).status_code == 401
        assert flow.refresh(tokens["refresh_token"]).status_code == 400

    def test_refresh_rotates(self, flow):
        first = flow.connect()
        second = flow.refresh(first["refresh_token"]).json()
        assert second["refresh_token"] != first["refresh_token"]
        assert flow.call(second["access_token"]).status_code == 200
        assert flow.refresh(second["refresh_token"], resource=flow.resource).status_code == 200

    def test_a_retry_is_not_a_theft_but_a_later_reuse_is(self, flow):
        first = flow.connect()
        second = flow.refresh(first["refresh_token"]).json()
        assert flow.refresh(first["refresh_token"]).status_code == 200
        flow.sql("UPDATE auth_tokens SET rotated_at = '2020-01-01 00:00:00' WHERE rotated_at IS NOT NULL")
        assert flow.refresh(first["refresh_token"]).json()["error"] == "invalid_grant"
        assert flow.refresh(second["refresh_token"]).json()["error"] == "invalid_grant"
        assert flow.call(second["access_token"]).status_code == 401

    @pytest.mark.parametrize("changes, error", [
        ({"client_id": "other"}, "invalid_grant"), ({"refresh_token": "kirak_rt_x"}, "invalid_grant"),
        ({"resource": f"{BASE_URL}/mcp/admin_desk/"}, "invalid_grant"),
        ({"resource": f"{BASE_URL}/mcp/other/"}, "invalid_target"),
    ])
    def test_refresh_is_refused(self, flow, changes, error):
        form = {"refresh_token": flow.connect()["refresh_token"], **changes}
        assert flow.refresh(form.pop("refresh_token"), **form).json()["error"] == error

    def test_an_expired_refresh_token(self, flow):
        tokens = flow.connect()
        flow.sql("UPDATE auth_tokens SET expires_at = '2020-01-01 00:00:00' WHERE token_type = 'oauth_refresh'")
        assert flow.refresh(tokens["refresh_token"]).json()["error"] == "invalid_grant"
        assert flow.call(tokens["access_token"]).status_code == 401

    def test_an_expired_access_token(self, flow, monkeypatch):
        from kirak.auth.oauth_server import tokens as tokens_module
        real = tokens_module.now_in_milliseconds
        monkeypatch.setattr(tokens_module, "now_in_milliseconds", lambda: real() - 7200)
        assert flow.call(flow.connect()["access_token"]).status_code == 401

    def test_bad_token_requests(self, flow):
        assert flow.http.post("/oauth/token", json={}).json()["error"] == "invalid_request"
        answer = flow.http.post("/oauth/token", data={"grant_type": "password", "client_id": "x"})
        assert answer.json()["error"] == "unsupported_grant_type"
        answer = flow.http.post("/oauth/token", data={"grant_type": "refresh_token"})
        assert answer.json()["error"] == "invalid_request" and answer.headers["cache-control"] == "no-store"

    @pytest.mark.parametrize("kind", ["access_token", "refresh_token"])
    def test_revoke(self, flow, kind):
        tokens = flow.connect()

        def revoke(**form):
            return flow.http.post("/oauth/revoke", data=form).status_code
        assert revoke(token=tokens[kind], client_id="other") == 200
        assert flow.call(tokens["access_token"]).status_code == 200
        assert revoke(token=tokens[kind], client_id=flow.client_id) == 200
        assert flow.call(tokens["access_token"]).status_code == 401
        assert revoke(token="unknown") == 200


class TestAccountEvents:
    """What ends a user's connections, and what does not."""

    def _ended(self, flow, tokens):
        assert flow.call(tokens["access_token"]).status_code == 401
        assert flow.refresh(tokens["refresh_token"]).json()["error"] == "invalid_grant"

    def _logout(self, flow, logout_type):
        return flow.http.post("/auth/logout", json={"token": flow.login()["refreshToken"], "logout_type": logout_type})

    def test_password_change(self, flow):
        tokens, session = flow.connect(), flow.login()["accessToken"]
        new = "Another-Horse-8-Staple"
        answer = flow.http.post("/auth/change-password", headers=bearer(session), json={
            "current_password": PASSWORD, "new_password": new, "confirm_password": new})
        assert answer.status_code == 200, answer.text
        self._ended(flow, tokens)

    def test_password_reset(self, flow):
        tokens = flow.connect()
        user_id = flow.sql("SELECT id FROM users WHERE email = ?", ALICE)[0][0]
        flow.sql("INSERT INTO auth_tokens (id, user_id, token_hash, token_type) VALUES (?, ?, ?, 'password_reset')",
                 str(uuid7()), user_id, hashlib.sha256(b"jti").hexdigest())
        link = {"user_id": user_id, "email": ALICE, "jti": "jti", "exp": time.time() + 60}
        token = Fernet(os.environ["KIRAK_AUTH_VERIFICATION_KEY"]).encrypt(json.dumps(link).encode()).decode()
        new = "Another-Horse-8-Staple"
        answer = flow.http.post("/auth/reset-password", json={
            "token": token, "new_password": new, "confirm_password": new})
        assert answer.status_code == 200, answer.text
        self._ended(flow, tokens)
        assert flow.sql("SELECT COUNT(*) FROM auth_oauth_grants") == [(0,)]

    def test_close_account(self, flow):
        tokens, session = flow.connect(), flow.login()["accessToken"]
        answer = flow.http.post("/auth/close-account", json={"password": PASSWORD}, headers=bearer(session))
        assert answer.status_code == 200, answer.text
        self._ended(flow, tokens)
        assert flow.sql("SELECT COUNT(*) FROM auth_oauth_grants") == [(0,)]

    def test_log_out_everywhere_but_not_a_single_logout(self, flow):
        tokens = flow.connect()
        for logout_type in ("single", "others"):
            answer = self._logout(flow, logout_type)
            assert answer.status_code == 200, answer.text
        assert flow.call(tokens["access_token"]).status_code == 200
        assert self._logout(flow, "all").status_code == 200
        self._ended(flow, tokens)

    def test_a_connected_app_cannot_sign_its_user_out(self, flow):
        tokens, session = flow.connect(), flow.login()
        flow.http.post("/auth/logout", json={"token": tokens["refresh_token"], "logout_type": "all"})
        kept = flow.http.post("/auth/refresh-token", json={"refreshToken": session["refreshToken"]})
        assert kept.status_code == 200, kept.text

    def test_deactivation_ends_them_for_good(self, flow):
        tokens = flow.connect()
        kirak = flow.http.app.state.kirak

        async def set_active(value):
            with as_system():
                await kirak.update("users", {"email": ALICE}, {"is_active": value})
        flow.http.portal.call(set_active, False)
        assert flow.call(tokens["access_token"]).status_code in (401, 403)
        flow.http.portal.call(set_active, True)
        self._ended(flow, tokens)

    def test_a_role_change_counts_at_once(self, flow):
        flow.sql("UPDATE users SET role = 'admin' WHERE email = ?", ALICE)
        flow.use_server("admin_desk")
        tokens = flow.connect()
        assert flow.call(tokens["access_token"]).status_code == 200
        flow.sql("UPDATE users SET role = 'user' WHERE email = ?", ALICE)
        assert flow.call(tokens["access_token"]).status_code == 403
        assert flow.refresh(tokens["refresh_token"]).json()["error"] == "invalid_grant"


class TestConnectedApps:
    def test_list_and_disconnect(self, flow):
        tokens, session = flow.connect(), bearer(flow.login()["accessToken"])
        listed = flow.http.get("/auth/connected-apps", headers=session).json()["data"]
        assert [(app["client_name"], app["server"]) for app in listed] == [("Helper", "support")]
        other = bearer(flow.login(BOB)["accessToken"])
        assert flow.http.get("/auth/connected-apps", headers=other).json()["data"] == []
        url = f"/auth/connected-apps/{listed[0]['id']}"
        assert flow.http.delete(url, headers=other).status_code == 404
        assert flow.call(tokens["access_token"]).status_code == 200
        assert flow.http.delete(url, headers=session).status_code == 200
        assert flow.call(tokens["access_token"]).status_code == 401
        assert flow.http.get("/auth/connected-apps", headers=session).json()["data"] == []
        assert flow.http.delete(url, headers=session).status_code == 404
        assert flow.http.get("/auth/connected-apps").status_code == 401

    def test_ended_grants_are_cleaned_up_on_the_next_connection(self, flow):
        flow.connect()
        flow.sql("DELETE FROM auth_tokens WHERE token_type = 'oauth_refresh'")
        flow.sql("UPDATE auth_oauth_grants SET created_at = '2020-01-01 00:00:00'")
        flow.connect()
        assert flow.sql("SELECT COUNT(*) FROM auth_oauth_grants") == [(1,)]


class TestSignInPage:
    def test_headers_and_content(self, start):
        flow = start(branding={"logo": "https://cdn.example/logo.png", "website_url": "https://www.example.com"})
        answer = flow.http.get("/oauth/sign-in")
        policy = answer.headers["content-security-policy"]
        assert "frame-ancestors 'none'" in policy and "unsafe-inline" not in policy
        nonce = policy.split("script-src 'nonce-")[1].split("'")[0]
        assert f'<script nonce="{nonce}">' in answer.text and f'<style nonce="{nonce}">' in answer.text
        assert answer.headers["cache-control"] == "no-store" and answer.headers["x-frame-options"] == "DENY"
        assert "https://cdn.example/logo.png" in answer.text and "https://www.example.com" in answer.text

    def test_no_sign_up_link_when_registration_is_closed(self, start):
        flow = start(branding={"website_url": "https://www.example.com"}, auth={"registration": "closed"})
        assert "www.example.com" not in flow.http.get("/oauth/sign-in").text

    def test_an_error_is_escaped(self, flow):
        answer = flow.authorize(client_id="https://x.example/<script>alert(1)</script>")
        assert answer.status_code == 400 and "<script>alert" not in answer.text

    def test_a_social_sign_in_may_return_to_it(self, start, monkeypatch):
        monkeypatch.setenv("SOCIAL_AUTH_GITHUB_SECRET", "s")
        flow = start(auth={"social_providers": ["github"], "social": {"github": {"client_id": "c"}}})
        assert "Continue with Github" in flow.http.get("/oauth/sign-in").text
        query = {"code_challenge": CHALLENGE, "code_challenge_method": "S256"}
        answer = flow.http.get("/auth/github/login", follow_redirects=False,
                               params={**query, "redirect_to": f"{BASE_URL}/oauth/sign-in"})
        assert answer.headers["location"].startswith("https://github.com/"), answer.text
        refused = flow.http.get("/auth/github/login", follow_redirects=False,
                                params={**query, "redirect_to": f"{BASE_URL}/oauth/other"})
        assert refused.status_code == 400


class TestConfiguration:
    def _problems(self, check=check_manifest_basic, base_url=BASE_URL, **oauth):
        data = {"database": {"name": "x"}, "modules": ["mcp"], "mcp": {"oauth": {"enabled": True, **oauth}}}
        if base_url:
            data["base_url"] = base_url
        problems = check(data) if check is check_manifest_basic else check(data, extra=True)
        return [(problem.code, problem.path) for problem in problems]

    def test_valid(self):
        assert self._problems(login_page_url="http://localhost:5173/connect") == []

    @pytest.mark.parametrize("url", ["http://app.example.com/connect", "/connect", "https://a.example/#x"])
    def test_login_page_url(self, url):
        assert self._problems(login_page_url=url) == [("invalid_oauth_url", "mcp.oauth.login_page_url")]

    def test_base_url(self):
        assert self._problems(base_url="http://app.example.com") == [("invalid_oauth_url", "base_url")]
        assert ("oauth_base_url_missing", "base_url") in self._problems(check_manifest, base_url="")

    @pytest.mark.parametrize("oauth", [{"registration": "ajar"}, {"access_token_minutes": 0}, {"surprise": 1}])
    def test_schema(self, oauth):
        assert self._problems(**oauth)

    def test_startup_needs_base_url(self, start):
        with pytest.raises(ConfigurationError, match="base_url"):
            start(base_url="")

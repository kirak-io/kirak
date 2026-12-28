# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The browser side of the connect flow over HTTP: the GET that starts the redirect, the callback that sends the
user back to the app, and the refusals that answer with the problem's status and code."""
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from kirak.core.context import reset_user_context, set_user_context
from kirak.core.exceptions import KirakException
from kirak.integrations.state import STATE_COOKIE
from tests.test_integrations.test_connect_flow import (  # noqa: F401  (fixtures)
    GITHUB, RETURN_TO, env, github_answers, make_module, provider, query,
)


def _app(module):
    app = FastAPI()

    @app.exception_handler(KirakException)
    async def problem(request, exc):
        return JSONResponse({"error": exc.code}, status_code=exc.status_code)

    app.include_router(module.router(), prefix="/integrations")
    return app


@pytest.fixture
def client(env, provider):
    token = set_user_context({"user_id": 7, "role": "user"})
    module = make_module(env, {"github": GITHUB})
    github_answers(provider)
    yield TestClient(_app(module), base_url="https://kirak.example"), module
    reset_user_context(token)


async def _ticket(module):
    result = await module.start_connect({"integration": "github", "return_to": RETURN_TO})
    return query(result["data"]["connect_url"], "ticket")


class TestConnectRedirect:
    async def test_the_get_redirects_to_the_provider_and_sets_the_state_cookie(self, client):
        test_client, module = client
        ticket = await _ticket(module)
        response = test_client.get(f"/integrations/github/connect?ticket={ticket}", follow_redirects=False)
        assert response.status_code == 302
        location = response.headers["location"]
        assert location.startswith("https://github.com/login/oauth/authorize?")
        cookie = response.headers["set-cookie"].lower()
        assert STATE_COOKIE in cookie
        # A form_post callback is a cross-site POST, which carries no SameSite=Lax cookie.
        assert "samesite=none" in cookie and "secure" in cookie and "httponly" in cookie
        assert "path=/integrations/github/callback" in cookie

    async def test_a_replayed_ticket_answers_400(self, client):
        test_client, module = client
        ticket = await _ticket(module)
        test_client.get(f"/integrations/github/connect?ticket={ticket}", follow_redirects=False)
        replay = test_client.get(f"/integrations/github/connect?ticket={ticket}", follow_redirects=False)
        assert replay.status_code == 400 and replay.json() == {"error": "INTEGRATION_STATE_INVALID"}


class TestCallback:
    async def test_the_callback_sends_the_user_back_connected(self, client):
        test_client, module = client
        ticket = await _ticket(module)
        opened = test_client.get(f"/integrations/github/connect?ticket={ticket}", follow_redirects=False)
        state = query(opened.headers["location"], "state")
        callback = test_client.get(f"/integrations/github/callback?state={state}&code=abc", follow_redirects=False)
        assert callback.status_code == 302
        target = urlsplit(callback.headers["location"])
        assert f"{target.scheme}://{target.netloc}{target.path}" == RETURN_TO
        assert parse_qs(target.query) == {"integration": ["github"], "status": ["connected"]}
        assert "kirak_integration_state=\"\"" in callback.headers["set-cookie"] or \
            "Max-Age=0" in callback.headers["set-cookie"]

    async def test_the_provider_refusal_goes_back_with_the_error(self, client):
        test_client, module = client
        ticket = await _ticket(module)
        opened = test_client.get(f"/integrations/github/connect?ticket={ticket}", follow_redirects=False)
        state = query(opened.headers["location"], "state")
        callback = test_client.get(f"/integrations/github/callback?state={state}&error=access_denied",
                                   follow_redirects=False)
        assert callback.status_code == 302
        assert parse_qs(urlsplit(callback.headers["location"]).query)["error"] == ["INTEGRATION_CANCELLED"]

    async def test_a_callback_without_the_cookie_answers_400(self, client):
        test_client, module = client
        ticket = await _ticket(module)
        opened = test_client.get(f"/integrations/github/connect?ticket={ticket}", follow_redirects=False)
        state = query(opened.headers["location"], "state")
        test_client.cookies.clear()
        callback = test_client.get(f"/integrations/github/callback?state={state}&code=abc", follow_redirects=False)
        assert callback.status_code == 400 and callback.json() == {"error": "INTEGRATION_STATE_INVALID"}

    async def test_a_callback_with_a_forged_state_answers_400(self, client):
        test_client, _ = client
        response = test_client.get("/integrations/github/callback?state=forged.value&code=abc",
                                   follow_redirects=False)
        assert response.status_code == 400 and response.json() == {"error": "INTEGRATION_STATE_INVALID"}


class TestFormPostCallback:
    """A provider that answers with response_mode=form_post sends the code and state as a form POST."""

    def _state(self, test_client, ticket):
        opened = test_client.get(f"/integrations/github/connect?ticket={ticket}", follow_redirects=False)
        return query(opened.headers["location"], "state")

    async def test_a_form_post_callback_connects(self, client):
        test_client, module = client
        state = self._state(test_client, await _ticket(module))
        callback = test_client.post("/integrations/github/callback", data={"state": state, "code": "abc"},
                                    follow_redirects=False)
        assert callback.status_code == 303
        assert parse_qs(urlsplit(callback.headers["location"]).query) == {
            "integration": ["github"], "status": ["connected"]}
        assert "max-age=0" in callback.headers["set-cookie"].lower()

    async def test_a_form_post_refusal_goes_back_with_the_error(self, client):
        test_client, module = client
        state = self._state(test_client, await _ticket(module))
        callback = test_client.post("/integrations/github/callback", data={"state": state, "error": "access_denied"},
                                    follow_redirects=False)
        assert callback.status_code == 303
        assert parse_qs(urlsplit(callback.headers["location"]).query)["error"] == ["INTEGRATION_CANCELLED"]

    async def test_the_form_is_read_not_the_query(self, client):
        test_client, module = client
        state = self._state(test_client, await _ticket(module))
        callback = test_client.post(f"/integrations/github/callback?state={state}&code=abc", data={"other": "x"},
                                    follow_redirects=False)
        # The query's state and code are not used: the form has none, so the callback is refused.
        assert callback.status_code == 400 and callback.json()["error"] != "INTEGRATION_CANCELLED"

    async def test_a_body_that_is_not_a_form_answers_400(self, client):
        test_client, module = client
        state = self._state(test_client, await _ticket(module))
        callback = test_client.post("/integrations/github/callback", json={"state": state, "code": "abc"},
                                    follow_redirects=False)
        assert callback.status_code == 400 and callback.json() == {"error": "VALIDATION_ERROR"}

    async def test_a_form_post_without_the_cookie_answers_400(self, client):
        test_client, module = client
        state = self._state(test_client, await _ticket(module))
        test_client.cookies.clear()
        callback = test_client.post("/integrations/github/callback", data={"state": state, "code": "abc"},
                                    follow_redirects=False)
        assert callback.status_code == 400 and callback.json() == {"error": "INTEGRATION_STATE_INVALID"}

    def test_both_methods_are_in_the_api_description(self, client):
        test_client, _ = client
        operations = test_client.app.openapi()["paths"]["/integrations/{name}/callback"]
        assert set(operations) == {"get", "post"}
        assert operations["get"]["operationId"] != operations["post"]["operationId"]


async def test_on_plain_http_the_state_cookie_stays_lax(env, provider):
    token = set_user_context({"user_id": 7, "role": "user"})
    try:
        module = make_module(env, {"github": GITHUB}, base_url="http://localhost:8000")
        test_client = TestClient(_app(module), base_url="http://localhost:8000")
        ticket = await _ticket(module)
        response = test_client.get(f"/integrations/github/connect?ticket={ticket}", follow_redirects=False)
        cookie = response.headers["set-cookie"].lower()
        assert "samesite=lax" in cookie and "secure" not in cookie
    finally:
        reset_user_context(token)


class TestListConnectionsOverHttp:
    """The listing carries dates, which the database returns as datetimes; the route must answer 200
    with them as text, not fail with a 500."""

    @pytest.fixture(autouse=True)
    def signed_in(self, monkeypatch):
        """The routes need a signed-in caller; the module has no auth here, so a guest would answer 401."""
        def auth_dependency(auth):
            async def dependency(model_name=None, request=None):
                return {"user_id": 7, "role": "user"}
            return dependency
        monkeypatch.setattr("kirak.auth.operations.get_current_user.get_auth_dependency", auth_dependency)

    def _row(self, module, **dates):
        module._kirak.rows("integration_connections").append({
            "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 7, "integration": "github", "account_label": "octo", "status": "active",
            "scopes": "repo read:org", "account_id": "42", "credentials": "", **dates})

    def test_a_connection_with_real_dates_is_listed(self, client):
        test_client, module = client
        self._row(module, expires_at=datetime(2026, 10, 21, 8, 40, 41), created_at=datetime(2026, 10, 20, 7, 2, 18))
        response = test_client.get("/integrations/connections")
        assert response.status_code == 200
        item = response.json()["data"]["connections"][0]
        assert item["expires_at"] == "2026-10-21T08:40:41Z" and item["created_at"] == "2026-10-20T07:02:18Z"
        assert item["account_label"] == "octo" and item["scopes"] == ["repo", "read:org"]

    def test_a_timezone_aware_date_is_listed_in_utc(self, client):
        test_client, module = client
        self._row(module, expires_at=datetime(2026, 10, 21, 8, 40, 41, tzinfo=timezone.utc), created_at=None)
        item = test_client.get("/integrations/connections").json()["data"]["connections"][0]
        assert item["expires_at"] == "2026-10-21T08:40:41Z"
        assert item["created_at"] is None

    def test_a_connection_without_an_expiry_is_listed(self, client):
        test_client, module = client
        self._row(module, expires_at=None, created_at=datetime(2026, 10, 20, 7, 2, 18))
        item = test_client.get("/integrations/connections").json()["data"]["connections"][0]
        assert item["expires_at"] is None

    async def test_the_listing_right_after_a_real_connect_answers_200(self, client):
        test_client, module = client
        ticket = await _ticket(module)
        redirect = test_client.get(f"/integrations/github/connect?ticket={ticket}", follow_redirects=False)
        state = query(redirect.headers["location"], "state")
        test_client.get(f"/integrations/github/callback?code=c1&state={state}", follow_redirects=False)
        assert test_client.get("/integrations/connections").status_code == 200


def test_the_browser_steps_are_documented_as_redirects():
    """openapi.json claims no JSON 200 for the connect, callback and log-in hop routes: they redirect."""
    from types import SimpleNamespace

    from fastapi.openapi.utils import get_openapi

    from kirak.integrations.router import get_router

    app = FastAPI()
    app.include_router(get_router(SimpleNamespace()), prefix="/integrations")
    paths = get_openapi(title="t", version="1", routes=app.routes)["paths"]
    codes = {(method, path): set(op["responses"]) - {"422"}
             for path, ops in paths.items() for method, op in ops.items()}
    assert codes[("get", "/integrations/{name}/connect")] == {"302"}
    assert codes[("get", "/integrations/{name}/callback")] == {"302"}
    assert codes[("post", "/integrations/{name}/callback")] == {"303"}
    assert codes[("get", "/integrations/{name}/callback/login")] == {"302"}
    assert codes[("post", "/integrations/{name}/connect")] == {"200"}

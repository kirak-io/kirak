# SPDX-License-Identifier: Apache-2.0
"""The MCP Python SDK's own OAuth client connects to a Kirak MCP server, knowing only its URL."""
import pytest

pytest.importorskip("mcp.server.mcpserver")

import httpx2  # noqa: E402
from mcp.client.auth import AuthorizationCodeResult, OAuthClientProvider  # noqa: E402
from mcp.client.client import Client  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402
from mcp.shared.auth import OAuthClientMetadata  # noqa: E402

from tests.test_auth.oauth_app import (  # noqa: E402
    ALICE, BASE_URL, PASSWORD, REDIRECT, bearer, build_app, params_of, sql,
)

DOCUMENT_URL = "https://client.example.net/client.json"


class Storage:
    def __init__(self):
        self.tokens = self.client = None

    async def get_tokens(self):
        return self.tokens

    async def set_tokens(self, tokens):
        self.tokens = tokens

    async def get_client_info(self):
        return self.client

    async def set_client_info(self, client):
        self.client = client


class Person:
    """Signs in and approves, as the sign-in page does."""

    def __init__(self, http):
        self.http = http
        self.sign_ins = 0
        self.answer = {}

    async def open_browser(self, url):
        self.sign_ins += 1
        page = (await self.http.get(url)).headers["location"]
        session = (await self.http.post("/auth/login", json={"email": ALICE, "password": PASSWORD})).json()["data"]
        decided = await self.http.post("/oauth/authorize/decision", headers=bearer(session["accessToken"]), json={
            "oauth_request": params_of(page)["oauth_request"], "approve": True})
        self.answer = params_of(decided.json()["data"]["redirect"])

    async def callback(self):
        return AuthorizationCodeResult(code=self.answer["code"], state=self.answer.get("state"),
                                       iss=self.answer.get("iss"))


@pytest.mark.parametrize("client_metadata_url", [None, DOCUMENT_URL])
async def test_connect_call_a_tool_and_refresh(tmp_path, monkeypatch, client_metadata_url):
    from kirak.auth.oauth_server import clients

    async def fetch_document(url):
        return {"client_id": url, "client_name": "SDK", "redirect_uris": [REDIRECT]}, 60
    monkeypatch.setattr(clients, "fetch_document", fetch_document)
    app = build_app(tmp_path, monkeypatch)
    storage = Storage()

    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url=BASE_URL) as browser:
            person = Person(browser)

            async def tools():
                provider = OAuthClientProvider(
                    f"{BASE_URL}/mcp/support/",
                    OAuthClientMetadata(client_name="SDK", redirect_uris=[REDIRECT]),
                    storage, person.open_browser, person.callback, client_metadata_url=client_metadata_url)
                async with httpx2.AsyncClient(transport=transport, base_url=BASE_URL, auth=provider) as http:
                    async with Client(streamable_http_client(f"{BASE_URL}/mcp/support/", http_client=http)) as client:
                        result = await client.call_tool("orders_fetch", {})
                        assert not result.is_error, result
                        return [tool.name for tool in (await client.list_tools()).tools]

            assert await tools() == ["orders_fetch"]
            assert person.sign_ins == 1
            assert (storage.client.client_id == DOCUMENT_URL) is (client_metadata_url is not None)

            # The stored tokens are enough for the next session.
            assert await tools() == ["orders_fetch"]
            assert person.sign_ins == 1

            # Disconnected: the client is told to sign the user in again, and can.
            sql(tmp_path, "DELETE FROM auth_tokens WHERE token_type = 'oauth_refresh'")
            assert await tools() == ["orders_fetch"]
            assert person.sign_ins == 2

# SPDX-License-Identifier: Apache-2.0
"""The Dev MCP kirak_login tool: a browser login started without api_key can be finished."""
import json
from unittest.mock import MagicMock, patch

import httpx
import pytest

pytest.importorskip("mcp")

import kirak.cli.auth.token_store as ts
from kirak.cli.auth.device_flow import STUDIO_URL, DeviceFlowState

_STATE = DeviceFlowState(device_code="dev_code", user_code="ABCD-1234",
                         verification_uri="https://studio.kirak.io/auth/activate?user_code=ABCD-1234",
                         expires_in=900, interval=1)


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(ts, "_config_path", lambda: tmp_path / "creds.json")
    monkeypatch.setattr(ts, "keyring", None)
    monkeypatch.delenv("KIRAK_API_KEY", raising=False)
    return tmp_path


def _answer(body: dict) -> MagicMock:
    response = MagicMock(spec=httpx.Response, status_code=200)
    response.json.return_value = body
    return response


async def _call(**args) -> dict:
    from kirak.cli.mcp_dev.server import build_server

    res = await build_server().call_tool("kirak_login", {"directory": None, **args})
    return json.loads(res.content[0].text)


@pytest.mark.asyncio
async def test_a_started_login_completes_with_wait(store):
    with patch("kirak.cli.commands.login.initiate_device_flow", return_value=_STATE):
        started = await _call()

    assert started["data"]["status"] == "pending"
    assert [(p["code"], p["next"]) for p in started["problems"]] == [("AUTHORIZATION_PENDING", "kirak login --wait")]

    studio = MagicMock(spec=httpx.Client)
    studio.post.return_value = _answer({"access_token": "approved_token"})
    with patch("kirak.cli.auth.device_flow.httpx.Client", return_value=studio):
        finished = await _call(wait=True, timeout=5)

    assert finished["ok"] is True
    assert finished["data"]["status"] == "authenticated"
    assert studio.post.call_args.kwargs["json"]["device_code"] == "dev_code"
    assert ts.get_stored_token(STUDIO_URL) == "approved_token"
    assert ts.load_device_code(STUDIO_URL) is None


@pytest.mark.asyncio
async def test_wait_returns_pending_while_the_user_has_not_approved(store):
    with patch("kirak.cli.commands.login.initiate_device_flow", return_value=_STATE):
        await _call()

    studio = MagicMock(spec=httpx.Client)
    studio.post.return_value = _answer({"error": "authorization_pending"})
    with patch("kirak.cli.auth.device_flow.httpx.Client", return_value=studio):
        pending = await _call(wait=True, timeout=1)

    assert pending["ok"] is True
    assert pending["data"]["status"] == "pending"
    assert ts.load_device_code(STUDIO_URL) is not None


@pytest.mark.asyncio
async def test_wait_without_a_started_login(store):
    data = await _call(wait=True)

    assert data["ok"] is False
    assert [(p["code"], p["next"]) for p in data["problems"]] == [("NO_PENDING_LOGIN", "kirak login --no-wait")]


@pytest.mark.asyncio
async def test_kirak_login_refuses_a_key_only_on_studios_401(store):
    """A 403 of the options call says nothing of the key: Studio's code, not API_KEY_REFUSED."""
    def answer(status: int, body: dict):
        response = httpx.Response(status, json=body, request=httpx.Request("GET", f"{STUDIO_URL}/api/deploy/options"))

        async def get(*_args, **_kwargs):
            return response
        client = MagicMock(spec=httpx.AsyncClient)
        client.get.side_effect = get

        async def aclose():
            return None
        client.aclose.side_effect = aclose
        return client

    with patch("kirak.cli.deploy.client.httpx.AsyncClient", return_value=answer(401, {"error": "UNAUTHORIZED"})):
        refused = await _call(api_key="bad_key")
    with patch("kirak.cli.deploy.client.httpx.AsyncClient",
               return_value=answer(403, {"error": "NOT_ALLOWED", "message": "No."})):
        forbidden = await _call(api_key="some_key")

    assert [p["code"] for p in refused["problems"]] == ["API_KEY_REFUSED"]
    assert [p["code"] for p in forbidden["problems"]] == ["NOT_ALLOWED"]
    assert ts.get_stored_token(STUDIO_URL) is None

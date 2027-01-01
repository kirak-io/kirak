# SPDX-License-Identifier: Apache-2.0
"""Unit tests for the deploy-related MCP tools in server.py.

These tests call tools via the public server.call_tool() API to verify
their compute logic and JSON envelope output.
"""
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("mcp")

from kirak.cli.deploy.state import save_deploy_state
from tests.test_cli.project_files import write_studio_file


def _make_project(tmp_path, deploy_state=None, project_id=None):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text('{"name": "test"}')
    if deploy_state:
        save_deploy_state(root, deploy_state)
    if project_id:
        write_studio_file(root, project_id)
    return root


# An unclaimed preview has no project.json: its project id is kept with its claim state in deploy.json
_UNCLAIMED_DEPLOY = {"preview_project_id": "42", "claim_code": "K7QM-3XRD", "claim_token": "ct_abc"}


# ---- kirak_claim_code ----

@pytest.mark.asyncio
async def test_kirak_claim_code_returns_code(tmp_path):
    from kirak.cli.mcp_dev.server import build_server
    server = build_server()
    root = _make_project(tmp_path, _UNCLAIMED_DEPLOY)

    res = await server.call_tool("kirak_claim_code", {"rotate": False, "directory": str(root)})
    data = json.loads(res.content[0].text)
    assert data["ok"] is True
    assert data["data"]["claim_code"] == "K7QM-3XRD"
    assert data["data"]["rotated"] is False


@pytest.mark.asyncio
async def test_kirak_claim_code_error_when_no_state(tmp_path):
    from kirak.cli.mcp_dev.server import build_server
    server = build_server()
    root = _make_project(tmp_path)

    res = await server.call_tool("kirak_claim_code", {"rotate": False, "directory": str(root)})
    data = json.loads(res.content[0].text)
    assert data["ok"] is False
    assert any(p["code"] == "NO_UNCLAIMED_DEPLOY" for p in data["problems"])


@pytest.mark.asyncio
async def test_kirak_claim_code_rotate(tmp_path):
    from kirak.cli.mcp_dev.server import build_server
    server = build_server()
    root = _make_project(tmp_path, _UNCLAIMED_DEPLOY)

    with patch("httpx.patch", return_value=MagicMock(status_code=200)) as mock_patch:
        res = await server.call_tool("kirak_claim_code", {"rotate": True, "directory": str(root)})

    data = json.loads(res.content[0].text)
    assert data["ok"] is True
    assert data["data"]["rotated"] is True
    new_code = data["data"]["claim_code"]
    assert new_code != "K7QM-3XRD"
    assert len(new_code) == 9  # XXXX-XXXX
    # Correct URL and body
    call_kwargs = mock_patch.call_args
    assert call_kwargs.args[0].endswith("/api/deploy/claim-code")
    assert "project_id" in call_kwargs.kwargs["json"]



@pytest.mark.asyncio
async def test_kirak_claim_code_rotate_sends_a_uuid_project_id_as_it_is(tmp_path):
    from kirak.cli.mcp_dev.server import build_server
    server = build_server()
    deploy = {**_UNCLAIMED_DEPLOY, "preview_project_id": "0193f7a2-6c1e-7b4d-9a2f-3e8c5d1b7a90"}
    root = _make_project(tmp_path, deploy)

    with patch("httpx.patch", return_value=MagicMock(status_code=200)) as mock_patch:
        res = await server.call_tool("kirak_claim_code", {"rotate": True, "directory": str(root)})

    assert json.loads(res.content[0].text)["ok"] is True
    assert mock_patch.call_args.kwargs["json"]["project_id"] == "0193f7a2-6c1e-7b4d-9a2f-3e8c5d1b7a90"

@pytest.mark.asyncio
async def test_kirak_claim_code_rotate_expired(tmp_path):
    from kirak.cli.mcp_dev.server import build_server
    server = build_server()
    root = _make_project(tmp_path, _UNCLAIMED_DEPLOY)

    with patch("httpx.patch", return_value=MagicMock(status_code=404)):
        res = await server.call_tool("kirak_claim_code", {"rotate": True, "directory": str(root)})

    data = json.loads(res.content[0].text)
    assert data["ok"] is False
    assert any(p["code"] == "PROJECT_NOT_FOUND" for p in data["problems"])


# ---- kirak_logout ----

@pytest.mark.asyncio
async def test_kirak_logout_clears_token(tmp_path):
    from kirak.cli.mcp_dev.server import build_server
    import kirak.cli.auth.token_store as ts
    server = build_server()

    config_path = tmp_path / "creds.json"
    config_path.write_text('{"token": "old_token"}')
    with patch.object(ts, "_config_path", return_value=config_path), \
         patch.object(ts, "keyring", None):
        res = await server.call_tool("kirak_logout", {"directory": None})

    data = json.loads(res.content[0].text)
    assert data["ok"] is True
    assert not config_path.exists()


# ---- kirak_login ----

@pytest.mark.asyncio
async def test_kirak_login_with_api_key_stores_token(tmp_path, monkeypatch):
    from kirak.cli.deploy.client import BearerAuth
    from kirak.cli.mcp_dev.server import build_server
    import kirak.cli.auth.token_store as ts
    monkeypatch.delenv("KIRAK_API_KEY", raising=False)
    server = build_server()

    config_path = tmp_path / "creds.json"
    with patch.object(ts, "_config_path", return_value=config_path), \
         patch.object(ts, "keyring", None), \
         patch("kirak.cli.deploy.client.fetch_options", new=AsyncMock(return_value={})) as options:
        res = await server.call_tool("kirak_login", {"api_key": "my_api_key", "directory": None})

    data = json.loads(res.content[0].text)
    assert data["ok"] is True
    assert data["data"]["status"] == "authenticated"
    assert data["problems"] == []
    assert config_path.exists()
    assert options.call_args.args[0] == BearerAuth("my_api_key")


@pytest.mark.asyncio
async def test_kirak_login_refuses_an_api_key_studio_refuses(tmp_path, monkeypatch):
    from kirak.cli.deploy.client import SESSION_EXPIRED, K1Error
    from kirak.cli.mcp_dev.server import build_server
    import kirak.cli.auth.token_store as ts
    monkeypatch.delenv("KIRAK_API_KEY", raising=False)
    server = build_server()

    config_path = tmp_path / "creds.json"
    refused = AsyncMock(side_effect=K1Error(SESSION_EXPIRED, "Session expired."))
    with patch.object(ts, "_config_path", return_value=config_path), \
         patch.object(ts, "keyring", None), \
         patch("kirak.cli.deploy.client.fetch_options", new=refused):
        res = await server.call_tool("kirak_login", {"api_key": "bad_key", "directory": None})

    data = json.loads(res.content[0].text)
    assert data["ok"] is False
    assert [p["code"] for p in data["problems"]] == ["API_KEY_REFUSED"]
    assert not config_path.exists()


@pytest.mark.asyncio
async def test_kirak_login_says_the_environment_key_wins(tmp_path, monkeypatch):
    from kirak.cli.mcp_dev.server import build_server
    import kirak.cli.auth.token_store as ts
    monkeypatch.setenv("KIRAK_API_KEY", "env_key")
    server = build_server()

    config_path = tmp_path / "creds.json"
    with patch.object(ts, "_config_path", return_value=config_path), \
         patch.object(ts, "keyring", None), \
         patch("kirak.cli.deploy.client.fetch_options", new=AsyncMock(return_value={})):
        res = await server.call_tool("kirak_login", {"api_key": "my_api_key", "directory": None})

    data = json.loads(res.content[0].text)
    assert data["ok"] is True
    assert config_path.exists()
    assert [(p["severity"], p["code"]) for p in data["problems"]] == [("warning", "API_KEY_IN_USE")]


@pytest.mark.asyncio
async def test_kirak_login_without_api_key_returns_device_flow(tmp_path):
    from kirak.cli.auth.device_flow import DeviceFlowState
    from kirak.cli.mcp_dev.server import build_server
    server = build_server()

    _state = DeviceFlowState(
        device_code="dev_code",
        user_code="ABCD-1234",
        verification_uri="https://studio.kirak.io/activate",
        expires_in=300,
        interval=5,
    )
    with patch("kirak.cli.commands.login.initiate_device_flow", return_value=_state), \
         patch("kirak.cli.commands.login.keep_device_code"):
        res = await server.call_tool("kirak_login", {"api_key": None, "directory": None})

    data = json.loads(res.content[0].text)
    assert data["ok"] is True
    assert data["data"]["status"] == "pending"
    assert data["data"]["user_code"] == "ABCD-1234"


# ---- kirak_deploy ----

def _deploy_result():
    return {"url": "https://test.kirak.dev"}, []


@pytest.mark.asyncio
async def test_kirak_deploy_passes_allow_data_loss(tmp_path):
    from kirak.cli.mcp_dev.server import build_server
    server = build_server()
    root = _make_project(tmp_path)

    fake = AsyncMock(return_value=_deploy_result())
    with patch("kirak.cli.deploy.engine.execute_deploy", new=fake):
        res = await server.call_tool("kirak_deploy", {"allow_data_loss": True, "directory": str(root)})

    assert json.loads(res.content[0].text)["ok"] is True
    assert fake.call_args.kwargs["allow_data_loss"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("args, wait", [({}, True), ({"wait": False}, False)])
async def test_kirak_deploy_waits_unless_told_not_to(tmp_path, args, wait):
    """wait=false returns the job_id after the upload, as `kirak deploy --no-wait`; never a menu or a question."""
    from kirak.cli.mcp_dev.server import build_server
    server = build_server()
    root = _make_project(tmp_path)

    fake = AsyncMock(return_value=_deploy_result())
    with patch("kirak.cli.deploy.engine.execute_deploy", new=fake):
        await server.call_tool("kirak_deploy", {**args, "directory": str(root)})

    kwargs = fake.call_args.kwargs
    assert kwargs["wait"] is wait
    assert kwargs.get("prompter") is None


@pytest.mark.asyncio
async def test_kirak_deploy_names_no_fixed_list_of_clouds():
    """The clouds come from Studio's options, so a new one needs no Core change."""
    from kirak.cli.mcp_dev.server import build_server
    tools = {tool.name: tool for tool in await build_server().list_tools()}
    assert "aws, gcp or azure" not in json.dumps(tools["kirak_deploy"].input_schema)


@pytest.mark.asyncio
async def test_kirak_deploy_is_marked_destructive():
    from kirak.cli.mcp_dev.server import build_server
    tools = {tool.name: tool for tool in await build_server().list_tools()}
    assert tools["kirak_deploy"].annotations.destructive_hint is True


@pytest.mark.asyncio
async def test_kirak_deploy_states_no_preview_lifetime():
    from kirak.cli.mcp_dev.server import build_server
    tools = {tool.name: tool for tool in await build_server().list_tools()}
    assert "hour" not in tools["kirak_deploy"].description


@pytest.mark.asyncio
async def test_other_tools_answer_while_a_deploy_runs(tmp_path):
    import asyncio
    import threading
    from kirak.cli.mcp_dev.server import build_server
    server = build_server()
    root = _make_project(tmp_path)
    started = threading.Event()
    release = threading.Event()

    async def blocking_deploy(*_args, **_kwargs):
        started.set()
        release.wait(30)
        return _deploy_result()

    with patch("kirak.cli.deploy.engine.execute_deploy", new=blocking_deploy):
        deploy = asyncio.create_task(server.call_tool("kirak_deploy", {"directory": str(root)}))
        try:
            assert await asyncio.to_thread(started.wait, 10)
            res = await asyncio.wait_for(
                server.call_tool("kirak_validate", {"kind": "manifest", "directory": str(root)}), 10)
            assert json.loads(res.content[0].text)["command"] == "validate"
            assert not deploy.done()
        finally:
            release.set()
        assert json.loads((await deploy).content[0].text)["ok"] is True


# ---- kirak_fmt ----

@pytest.mark.asyncio
async def test_kirak_fmt_formats_files(tmp_path):
    from kirak.cli.mcp_dev.server import build_server
    server = build_server()
    root = _make_project(tmp_path)
    # Write unformatted JSON
    (root / "kirak.json").write_text('{"name":"test","modules":[]}')

    res = await server.call_tool("kirak_fmt", {"check": False, "directory": str(root)})
    data = json.loads(res.content[0].text)
    assert data["ok"] is True
    assert "kirak.json" in data["data"]["changed"]


@pytest.mark.asyncio
async def test_kirak_fmt_check_detects_unformatted(tmp_path):
    from kirak.cli.mcp_dev.server import build_server
    server = build_server()
    root = _make_project(tmp_path)
    (root / "kirak.json").write_text('{"name":"test"}')  # no trailing newline, wrong indent

    res = await server.call_tool("kirak_fmt", {"check": True, "directory": str(root)})
    data = json.loads(res.content[0].text)
    # ok=False when files are unformatted
    assert data["ok"] is False or "unformatted" in data.get("data", {})


# ---- kirak_deploy ----

_PURCHASE_OPTIONS = {
    "targets": [{"target": "elastic", "available": True, "cost": "extra", "price": "15.00", "reason": None,
                 "name": "Elastic"}],
    "dedicated": {"target": "dedicated", "location": "nbg1", "sizes": [
        {"size": "cx23", "name": "Small", "cores": 2, "memory_gb": 4, "disk_gb": 40, "price": "4.50"}]},
}



# ---- kirak_deploy_options ----

@pytest.mark.asyncio
async def test_kirak_deploy_options_lists_where_a_new_instance_can_run_and_its_price(tmp_path):
    """Without it an agent saw prices only through a deploy that stopped."""
    from kirak.cli.mcp_dev.server import build_server
    root = _make_project(tmp_path)
    upload = AsyncMock()
    with patch("kirak.cli.auth.token_store.get_token", MagicMock(return_value="tok")), \
            patch("kirak.cli.deploy.client.fetch_options", AsyncMock(return_value=_PURCHASE_OPTIONS)), \
            patch("kirak.cli.deploy.client.upload_deploy", upload):
        res = await build_server().call_tool("kirak_deploy_options", {"directory": str(root)})

    data = json.loads(res.content[0].text)["data"]
    assert [(row["type"], row["price"]) for row in data["targets"]] == [("elastic", "15.00")]
    assert data["dedicated"]["sizes"][0]["price"] == "4.50"
    upload.assert_not_awaited()


@pytest.mark.asyncio
async def test_kirak_deploy_options_needs_a_login(tmp_path):
    from kirak.cli.mcp_dev.server import build_server
    root = _make_project(tmp_path)
    with patch("kirak.cli.auth.token_store.get_token", MagicMock(return_value=None)):
        res = await build_server().call_tool("kirak_deploy_options", {"directory": str(root)})

    assert [p["code"] for p in json.loads(res.content[0].text)["problems"]] == ["NOT_LOGGED_IN"]


@pytest.mark.asyncio
async def test_kirak_deploy_options_is_read_only():
    from kirak.cli.mcp_dev.server import build_server
    tools = {tool.name: tool for tool in await build_server().list_tools()}
    annotations = tools["kirak_deploy_options"].annotations
    assert annotations.read_only_hint is True and annotations.open_world_hint is True

@pytest.mark.asyncio
@pytest.mark.parametrize("args", [{"type": "dedicated", "size": "cx23"}, {"type": "elastic"}])
async def test_kirak_deploy_never_buys_an_instance(tmp_path, args):
    """What must be bought waits for the user in Studio."""
    from kirak.cli.deploy.client import DraftWaiting
    from kirak.cli.mcp_dev.server import build_server
    server = build_server()
    root = _make_project(tmp_path)
    upload = AsyncMock(return_value=DraftWaiting("p1", "i1", "https://studio.kirak.io/d", "purchase"))

    with patch("kirak.cli.deploy.engine.run_preflight", AsyncMock(return_value=[])), \
            patch("kirak.cli.auth.token_store.get_token", MagicMock(return_value="tok")), \
            patch("kirak.cli.deploy.client.push_env", AsyncMock()), \
            patch("kirak.cli.deploy.client.upload_deploy", upload):
        res = await server.call_tool("kirak_deploy", {**args, "directory": str(root)})

    data = json.loads(res.content[0].text)
    assert data["ok"] is False
    assert data["data"]["reason"] == "purchase" and data["problems"][-1]["code"] == "DRAFT_WAITING"
    assert upload.await_args.kwargs["accepts_draft"] is True
@pytest.mark.asyncio
async def test_kirak_claim_code_refused_rotation_keeps_the_old_code(tmp_path):
    from kirak.cli.deploy.state import load_deploy_state
    from kirak.cli.mcp_dev.server import build_server
    server = build_server()
    root = _make_project(tmp_path, _UNCLAIMED_DEPLOY)
    refused = MagicMock(status_code=403)
    refused.json.return_value = {"error": "NOT_ALLOWED", "message": "Wrong claim token."}

    with patch("httpx.patch", return_value=refused):
        res = await server.call_tool("kirak_claim_code", {"rotate": True, "directory": str(root)})

    data = json.loads(res.content[0].text)
    assert data["ok"] is False
    assert [p["code"] for p in data["problems"]] == ["NOT_ALLOWED"]
    assert load_deploy_state(root)["claim_code"] == "K7QM-3XRD"


@pytest.mark.asyncio
async def test_kirak_logout_revokes_the_stored_token(tmp_path, monkeypatch):
    from kirak.cli.auth.device_flow import STUDIO_URL
    from kirak.cli.mcp_dev.server import build_server
    import kirak.cli.auth.token_store as ts
    server = build_server()
    monkeypatch.setenv("KIRAK_API_KEY", "the_api_key")

    config_path = tmp_path / "creds.json"
    config_path.write_text(json.dumps({"token": "cli_token", "studio_url": STUDIO_URL}))
    with patch.object(ts, "_config_path", return_value=config_path), \
         patch.object(ts, "keyring", None), \
         patch("httpx.post", return_value=MagicMock(status_code=200)) as mock_post:
        res = await server.call_tool("kirak_logout", {"directory": None})

    data = json.loads(res.content[0].text)
    assert data["ok"] is True
    assert mock_post.call_args.kwargs["json"] == {"token": "cli_token"}
    assert [p["code"] for p in data["problems"]] == ["API_KEY_IN_USE"]
    assert not config_path.exists()


def test_kirak_claim_code_is_open_world():
    import asyncio
    from kirak.cli.mcp_dev.server import build_server

    tools = {tool.name: tool for tool in asyncio.run(build_server().list_tools())}
    assert tools["kirak_claim_code"].annotations.open_world_hint is True


def test_the_tools_that_reach_the_network_are_open_world():
    import asyncio
    from kirak.cli.mcp_dev.server import build_server

    tools = {tool.name: tool for tool in asyncio.run(build_server().list_tools())}
    for name in ("kirak_login", "kirak_logs", "kirak_api_docs", "kirak_env_push"):
        assert tools[name].annotations.open_world_hint is True, name
    assert tools["kirak_logs"].annotations.read_only_hint is True


@pytest.mark.asyncio
async def test_kirak_login_reports_studios_code_when_it_cannot_check_the_key(tmp_path, monkeypatch):
    from kirak.cli.deploy.client import STUDIO_UNREACHABLE, K1Error
    from kirak.cli.mcp_dev.server import build_server
    import kirak.cli.auth.token_store as ts
    monkeypatch.delenv("KIRAK_API_KEY", raising=False)
    server = build_server()

    config_path = tmp_path / "creds.json"
    unreachable = AsyncMock(side_effect=K1Error(STUDIO_UNREACHABLE, "Studio cannot be reached"))
    with patch.object(ts, "_config_path", return_value=config_path), \
         patch.object(ts, "keyring", None), \
         patch("kirak.cli.deploy.client.fetch_options", new=unreachable):
        res = await server.call_tool("kirak_login", {"api_key": "my_key", "directory": None})

    data = json.loads(res.content[0].text)
    assert [p["code"] for p in data["problems"]] == ["STUDIO_UNREACHABLE"]
    assert not config_path.exists()


@pytest.mark.asyncio
async def test_kirak_env_push_is_the_commands_push(tmp_path):
    from kirak.cli.mcp_dev.server import build_server
    server = build_server()
    root = _make_project(tmp_path, project_id="42")
    (root / ".env").write_text("OPENAI_API_KEY=sk-abc\n")

    with patch("kirak.cli.deploy.env_push._declared_secret_names", return_value={"OPENAI_API_KEY"}), \
         patch("kirak.cli.deploy.client.get_token", return_value=None):
        res = await server.call_tool("kirak_env_push", {"directory": str(root)})

    assert [p["code"] for p in json.loads(res.content[0].text)["problems"]] == ["NOT_LOGGED_IN"]


@pytest.mark.parametrize("tool, patched, args", [
    ("kirak_env_push", "kirak.cli.commands.env_push.env_push_facts", {}),
    ("kirak_logs", "kirak.cli.mcp_dev.server.logs_facts", {}),
    ("kirak_login", "kirak.cli.commands.login.initiate_device_flow", {"api_key": None}),
])
@pytest.mark.asyncio
async def test_other_tools_answer_while_a_studio_call_waits(tmp_path, tool, patched, args):
    import asyncio
    import threading
    from kirak.cli.mcp_dev.server import build_server
    server = build_server()
    root = _make_project(tmp_path)
    started = threading.Event()
    release = threading.Event()

    def blocking(*_args, **_kwargs):
        started.set()
        release.wait(30)
        raise RuntimeError("released")

    with patch(patched, new=blocking):
        call = asyncio.create_task(server.call_tool(tool, {**args, "directory": str(root)}))
        try:
            assert await asyncio.to_thread(started.wait, 10)
            res = await asyncio.wait_for(
                server.call_tool("kirak_validate", {"kind": "manifest", "directory": str(root)}), 10)
            assert json.loads(res.content[0].text)["command"] == "validate"
            assert not call.done()
        finally:
            release.set()
        await call


@pytest.mark.asyncio
async def test_kirak_deploy_takes_type_not_host():
    from kirak.cli.mcp_dev.server import build_server
    tools = {tool.name: tool for tool in await build_server().list_tools()}
    properties = tools["kirak_deploy"].input_schema["properties"]
    assert "type" in properties and "host" not in properties
    assert "own-cloud" in json.dumps(properties["type"])


@pytest.mark.asyncio
async def test_kirak_deploy_passes_type_to_the_engine(tmp_path):
    from kirak.cli.mcp_dev.server import build_server
    server = build_server()
    root = _make_project(tmp_path)

    fake = AsyncMock(return_value=_deploy_result())
    with patch("kirak.cli.deploy.engine.execute_deploy", new=fake):
        await server.call_tool("kirak_deploy", {"type": "edge", "instance": "staging", "directory": str(root)})

    assert (fake.call_args.kwargs["instance_type"], fake.call_args.kwargs["instance"]) == ("edge", "staging")


@pytest.mark.asyncio
async def test_kirak_sdk_types_writes_the_file_kirak_json_names(tmp_path):
    from kirak.cli.mcp_dev.server import build_server
    root = tmp_path / "proj"
    (root / "models").mkdir(parents=True)
    (root / "kirak.json").write_text(json.dumps({
        "database": {"type": "sqlite", "name": "app.db"}, "sdk": {"types": "../web/api.gen.ts"}}), encoding="utf-8")
    server = build_server()

    async def call(check):
        result = await server.call_tool("kirak_sdk_types", {"check": check, "directory": str(root)})
        return json.loads(result.content[0].text)

    stale = await call(True)
    assert [p["code"] for p in stale["problems"]] == ["types_stale"]
    assert not (tmp_path / "web").exists()
    assert (await call(False))["data"]["written"] is True
    assert (await call(True))["ok"] is True

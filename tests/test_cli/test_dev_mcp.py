# SPDX-License-Identifier: Apache-2.0
"""The dev MCP server, driven the way a coding tool drives it: `python -m kirak dev mcp` as a
child process, MCP over its stdin/stdout."""
import json
import os
import sys
from contextlib import asynccontextmanager

import pytest

pytest.importorskip("mcp")
from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402

from kirak.__version__ import __version__  # noqa: E402
from tests.test_cli.leak_harness import CANARIES, CANARY_PROCESS_TOKEN, secret_project  # noqa: E402

TOOLS = {
    "kirak_project_info", "kirak_catalog", "kirak_schema", "kirak_validate", "kirak_env",
    "kirak_migration_status", "kirak_migration_preview", "kirak_upgrade_check",
    "kirak_recent_errors", "kirak_recent_requests", "kirak_request_trace", "kirak_recent_agent_runs",
    "kirak_api_docs",
    # Component A: deploy, auth, ops
    "kirak_deploy", "kirak_deploy_options", "kirak_claim_code", "kirak_login", "kirak_logout",
    "kirak_env_push", "kirak_logs", "kirak_fmt", "kirak_sdk_types",
}

# These tools mutate state; read_only_hint is correctly False for them.
_WRITE_TOOLS = {
    "kirak_deploy", "kirak_claim_code", "kirak_login", "kirak_logout",
    "kirak_env_push", "kirak_fmt", "kirak_sdk_types",
}


@asynccontextmanager
async def _session(cwd, *options):
    env = {**os.environ, "GITHUB_TOKEN": CANARY_PROCESS_TOKEN}
    params = StdioServerParameters(command=sys.executable, args=["-m", "kirak", "dev", "mcp", *options],
                                   cwd=str(cwd), env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            yield session


async def _call(session, tool, **arguments):
    result = await session.call_tool(tool, arguments)
    assert not result.is_error, result
    text = result.content[0].text
    return json.loads(text), text


@pytest.fixture
def project(tmp_path):
    return secret_project(tmp_path / "proj")


async def test_reports_the_kirak_version(project):
    env = {**os.environ, "GITHUB_TOKEN": CANARY_PROCESS_TOKEN}
    params = StdioServerParameters(command=sys.executable, args=["-m", "kirak", "dev", "mcp"], cwd=str(project), env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            info = (await session.initialize()).server_info
    assert (info.name, info.version) == ("kirak-dev", __version__)


async def test_lists_the_tools_all_read_only(project):
    async with _session(project) as session:
        tools = (await session.list_tools()).tools
        assert {t.name for t in tools} == TOOLS
        for tool in tools:
            expected = tool.name not in _WRITE_TOOLS
            assert tool.annotations.read_only_hint is expected, tool.name
            assert tool.description


async def test_tools_return_the_facts_envelope(project):
    async with _session(project) as session:
        info, _ = await _call(session, "kirak_project_info")
        assert (info["kirak_version"], info["command"], info["ok"]) == (__version__, "info", True)
        assert info["data"]["models"]["names"] == ["posts"]

        modules, _ = await _call(session, "kirak_catalog")
        assert modules["command"] == "modules" and any(m["name"] == "payments" for m in modules["data"])
        stripe, _ = await _call(session, "kirak_catalog", module="payments", provider="stripe")
        assert stripe["command"] == "providers" and stripe["data"]["type"] == "stripe"
        payments, _ = await _call(session, "kirak_catalog", module="payments")
        assert payments["data"]["name"] == "payments" and payments["data"]["api_notes"]
        ai_models, _ = await _call(session, "kirak_catalog", listing="ai_model_providers")
        assert ai_models["command"] == "catalog" and any(p["name"] == "openai" for p in ai_models["data"])
        social, _ = await _call(session, "kirak_catalog", listing="social_providers")
        assert any(p["name"] == "google-oauth2" for p in social["data"])

        schema, _ = await _call(session, "kirak_schema", name="agent")
        assert schema["data"]["x-kirak-version"] == __version__

        env, _ = await _call(session, "kirak_env")
        assert env["command"] == "env" and any(v["name"] == "DB_PASSWORD" for v in env["data"])

        preview, _ = await _call(session, "kirak_migration_preview")
        # A new project: the first migration, creating every table.
        assert preview["ok"] is True and preview["data"]["changes"] is True


async def test_validate_checks_a_draft_without_writing_it(project):
    before = (project / "kirak.json").read_text(encoding="utf-8")
    async with _session(project) as session:
        ok, _ = await _call(session, "kirak_validate", kind="models")
        assert ok["data"]["valid"] is True
        draft = {"table": "posts", "schema": {"title": {"type": "strng"}}}
        bad, _ = await _call(session, "kirak_validate", kind="models", drafts={"model:posts": draft})
        assert bad["ok"] is False
        assert [p["code"] for p in bad["problems"]] == ["schema_enum"]
    assert (project / "kirak.json").read_text(encoding="utf-8") == before


async def test_usage_errors_are_problems_not_crashes(project):
    async with _session(project) as session:
        bad, _ = await _call(session, "kirak_schema", name="nope")
        assert [p["code"] for p in bad["problems"]] == ["bad_argument"]
        bad, _ = await _call(session, "kirak_catalog", provider="stripe")
        assert [p["code"] for p in bad["problems"]] == ["bad_argument"]
        bad, _ = await _call(session, "kirak_catalog", listing="nope")
        assert [p["code"] for p in bad["problems"]] == ["bad_argument"]


async def test_starts_outside_a_project(tmp_path):
    async with _session(tmp_path) as session:
        info, _ = await _call(session, "kirak_project_info")
        assert [p["code"] for p in info["problems"]] == ["not_a_project"]
        modules, _ = await _call(session, "kirak_catalog")  # installed facts need no project
        assert modules["ok"] is True
        info, _ = await _call(session, "kirak_project_info", directory=str(secret_project(tmp_path / "p")))
        assert info["ok"] is True


async def test_no_secret_leaks(project):
    async with _session(project) as session:
        outputs = []
        for tool, args in [("kirak_project_info", {}), ("kirak_catalog", {"module": "payments"}),
                           ("kirak_env", {}), ("kirak_validate", {}), ("kirak_migration_status", {}),
                           ("kirak_migration_preview", {}), ("kirak_upgrade_check", {})]:
            outputs.append((await _call(session, tool, **args))[1])
    for text in outputs:
        for canary in CANARIES:
            assert canary not in text


async def test_live_tools_over_stdio(project):
    """The live tools answer through the server too; here from kirak.log (no monitoring store)."""
    (project / "logs").mkdir()
    (project / "logs" / "kirak.log").write_text(
        "2026-09-26 10:00:01,002 - [r-1] - kirak - ERROR - [user:-] - boom\n", encoding="utf-8")
    async with _session(project) as session:
        errors, _ = await _call(session, "kirak_recent_errors")
        assert errors["command"] == "dev recent-errors"
        assert errors["data"]["source"] == "log" and errors["data"]["errors"][0]["message"] == "boom"
        assert [p["code"] for p in errors["problems"]] == ["no_monitoring_store"]
        docs, _ = await _call(session, "kirak_api_docs", url="http://127.0.0.1:1/docs")
        assert [p["code"] for p in docs["problems"]] == ["app_not_reachable"]


async def test_read_only_offers_only_the_tools_that_change_nothing(project):
    async with _session(project, "--read-only", "--features", "facts,debug") as session:
        tools = (await session.list_tools()).tools
        assert {t.name for t in tools} == {"kirak_project_info", "kirak_catalog", "kirak_schema", "kirak_validate",
                                          "kirak_env", "kirak_migration_status", "kirak_migration_preview",
                                          "kirak_upgrade_check", "kirak_recent_errors", "kirak_recent_requests",
                                          "kirak_request_trace", "kirak_recent_agent_runs", "kirak_api_docs"}
        info, _ = await _call(session, "kirak_project_info")
        assert info["ok"] is True


@pytest.mark.parametrize("features, read_only, expected", [
    (("deploy",), False, {"kirak_deploy", "kirak_deploy_options", "kirak_claim_code", "kirak_login",
                          "kirak_logout", "kirak_env_push", "kirak_logs"}),
    (("deploy",), True, {"kirak_deploy_options", "kirak_logs"}),
    (("facts", "debug", "deploy"), True, TOOLS - _WRITE_TOOLS),
    (("facts", "debug", "deploy"), False, TOOLS),
])
async def test_features_and_read_only_choose_the_tools(features, read_only, expected):
    from kirak.cli.mcp_dev.server import build_server
    server = build_server(features, read_only)
    assert {t.name for t in await server.list_tools()} == expected


def test_every_tool_has_a_feature_group():
    from kirak.cli.mcp_dev.server import TOOL_FEATURES
    assert set(TOOL_FEATURES) == TOOLS


@pytest.mark.parametrize("value", ["facts,nope", ",", "Facts"])
def test_an_unknown_feature_is_a_usage_error(value):
    from tests.test_cli.leak_harness import run_cli

    result = run_cli(["dev", "mcp", "--features", value])
    assert result.exit_code == 2
    assert "Choose from: facts, debug, deploy" in result.stderr


def test_top_level_help_names_no_removed_db_subcommand():
    from kirak.cli.app import _COMMANDS

    assert _COMMANDS["db"][-1] == "Database migrations: makemigrations, migrate, status, reset."


def test_without_the_mcp_package_it_says_what_to_install(monkeypatch):
    from kirak.cli.commands import dev
    from tests.test_cli.leak_harness import run_cli

    monkeypatch.setattr(dev.importlib.util, "find_spec", lambda name: None)
    result = run_cli(["dev", "mcp"])
    assert result.exit_code == 2
    assert 'pip install "kirak[dev-mcp]"' in result.stderr


def test_with_mcp_1_it_says_to_upgrade(monkeypatch):
    from kirak.cli.commands import dev
    from tests.test_cli.leak_harness import run_cli

    monkeypatch.setattr(dev, "module_exists", lambda name: name != dev.MCP_SERVER_MODULE)
    result = run_cli(["dev", "mcp"])
    assert result.exit_code == 2
    assert "version 2" in result.stderr


def test_python_dash_m_kirak(tmp_path):
    import subprocess
    out = subprocess.run([sys.executable, "-m", "kirak", "--version"], capture_output=True, text=True, cwd=tmp_path)
    assert out.returncode == 0 and out.stdout.strip() == f"kirak {__version__}"

# SPDX-License-Identifier: Apache-2.0
"""kirak mcp inspect: one server's tools as a client lists them, read from the files."""
import json
import os

import pytest

from kirak.cli import output
from tests.test_cli.leak_harness import assert_no_leak, run_cli, secret_project

SUPPORT = {
    "name": "support", "description": "Order lookups", "access": "User",
    "tools": {"posts_fetch": {"operation": "posts.fetch"}, "new_post": {"operation": "posts.create", "requires_confirmation": True}},
}


@pytest.fixture(autouse=True)
def restore_environ():
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = secret_project(tmp_path / "proj")
    manifest = json.loads((root / "kirak.json").read_text(encoding="utf-8"))
    manifest.update(modules=["mcp"], base_url="https://api.example.com")
    (root / "kirak.json").write_text(json.dumps(manifest), encoding="utf-8")
    (root / "mcp").mkdir()
    (root / "mcp" / "support.json").write_text(json.dumps(SUPPORT), encoding="utf-8")
    monkeypatch.chdir(root)
    return root


def _inspect(name="support"):
    result = run_cli(["mcp", "inspect", name, "--json"])
    return result, json.loads(result.stdout)


def test_tools_are_what_the_server_lists(project):
    from kirak.mcp.definitions import load_servers
    from kirak.mcp.tools import build_tools
    from kirak.validation import mcp_project_files

    result, envelope = _inspect()
    assert result.exit_code == output.EXIT_OK and envelope["ok"]
    data = envelope["data"]
    assert [t["name"] for t in data["tools"]] == ["posts_fetch", "new_post"]
    # The same definitions the running server answers tools/list with.
    _, models, _, _ = mcp_project_files(project)
    (server,), _ = load_servers(project / "mcp", project, models, ["mcp"])
    served = build_tools(list(server.tools), [], models)
    assert data["tools"][0] == served["posts_fetch"].definition.model_dump(mode="json", by_alias=True, exclude_none=True)
    assert data["tools"][0]["annotations"]["readOnlyHint"] is True
    assert data["requires_confirmation"] == ["new_post"]
    assert data["url"] == "https://api.example.com/mcp/support/"
    assert data["tool_list_tokens_estimate"] == -(-data["tool_list_bytes"] // 4)
    assert data["python_tools_listed"] is False
    assert_no_leak(result)


def test_client_config_reads_the_credential_from_the_environment(project):
    _, envelope = _inspect()
    clients = {c["client"]: c for c in envelope["data"]["clients"]}
    assert clients["Claude Code"]["config"] == (
        'claude mcp add --transport http support https://api.example.com/mcp/support/ '
        '--header "Authorization: Bearer ${KIRAK_MCP_TOKEN}"')
    grok_build = json.loads(clients["Grok Build"]["config"])
    assert grok_build == {"mcpServers": {"support": {"url": "https://api.example.com/mcp/support/",
                                                 "headers": {"Authorization": "Bearer ${env:KIRAK_MCP_TOKEN}"}}}}
    assert json.loads(clients["VS Code"]["config"])["servers"]["support"]["type"] == "http"
    assert 'bearer_token_env_var = "KIRAK_MCP_TOKEN"' in clients["Codex"]["config"]


def test_a_guest_server_needs_no_credential(project):
    (project / "mcp" / "support.json").write_text(json.dumps({**SUPPORT, "access": "Guest"}), encoding="utf-8")
    _, envelope = _inspect()
    configs = " ".join(c["config"] for c in envelope["data"]["clients"])
    assert "Authorization" not in configs and "KIRAK_MCP_TOKEN" not in configs


def test_the_url_follows_the_prefix_and_warns_without_base_url(project):
    manifest = json.loads((project / "kirak.json").read_text(encoding="utf-8"))
    manifest.pop("base_url")
    manifest["routes"] = {"module_prefixes": {"mcp": "/agents"}}
    (project / "kirak.json").write_text(json.dumps(manifest), encoding="utf-8")
    result, envelope = _inspect()
    assert result.exit_code == output.EXIT_OK
    assert envelope["data"]["url"] == "http://localhost:8000/agents/support/"
    assert [p["code"] for p in envelope["problems"]] == ["mcp_base_url_not_set"]


def test_an_unknown_server_is_a_usage_error(project):
    result, envelope = _inspect("nope")
    assert result.exit_code == output.EXIT_USAGE and envelope["data"] is None
    (problem,) = envelope["problems"]
    assert problem["code"] == "mcp_server_not_found" and "support" in problem["message"]


def test_a_server_whose_file_has_errors_shows_them(project):
    broken = {**SUPPORT, "tools": {"nothing_fetch": {"operation": "nothing.fetch"}}}
    (project / "mcp" / "support.json").write_text(json.dumps(broken), encoding="utf-8")
    result, envelope = _inspect()
    assert result.exit_code == output.EXIT_PROBLEMS
    assert [p["code"] for p in envelope["problems"]] == ["unknown_tool_ref", "mcp_server_not_found"]


def test_text_output(project):
    result = run_cli(["mcp", "inspect", "support"])
    assert result.exit_code == output.EXIT_OK
    assert "URL:     https://api.example.com/mcp/support/" in result.stdout
    assert "new_post" in result.stdout and "[confirmation]" in result.stdout
    assert "claude mcp add --transport http support" in result.stdout

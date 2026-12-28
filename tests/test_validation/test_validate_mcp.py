# SPDX-License-Identifier: Apache-2.0
"""kirak validate on MCP server files (mcp/*.json): the startup checks plus warnings."""
import json

from kirak.validation import validate_project

ORDERS = {"schema": {"email": {"type": "string"}}, "access": {"fetch": [{"role": "user"}]}}
SUPPORT = {"name": "support", "description": "Support tools", "tools": {"orders_fetch": {"operation": "orders.fetch"}}}


def _project(tmp_path, servers=(SUPPORT,), modules=("mcp",), raw=None):
    (tmp_path / "kirak.json").write_text(json.dumps({"database": {"name": "x"}, "modules": list(modules)}),
                                         encoding="utf-8")
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "orders.json").write_text(json.dumps(ORDERS), encoding="utf-8")
    (tmp_path / "mcp").mkdir()
    for i, server in enumerate(servers):
        (tmp_path / "mcp" / f"s{i}.json").write_text(json.dumps(server), encoding="utf-8")
    if raw is not None:
        (tmp_path / "mcp" / "raw.json").write_text(raw, encoding="utf-8")
    return tmp_path


def _codes(root, **kwargs):
    return [(p.severity, p.code) for p in validate_project(root, only="mcp", **kwargs)]


def test_a_valid_server_has_no_problems(tmp_path):
    assert _codes(_project(tmp_path)) == []


def test_built_in_models_can_be_tools(tmp_path):
    root = _project(tmp_path, servers=[{**SUPPORT, "tools": {"users_fetch": {"operation": "users.fetch"}, "auth_list_api_keys": {"operation": "auth.list_api_keys"}}}])
    assert _codes(root) == []


def test_the_startup_checks(tmp_path):
    root = _project(tmp_path, servers=[
        {**SUPPORT, "tools": {"customers_fetch": {"operation": "customers.fetch"}, "orders_delete": {"operation": "orders.delete"}, "payments_webhook": {"operation": "payments.webhook"}}},
        {**SUPPORT, "description": "the same name"},
        {"name": "Bad", "description": "x"},
    ], raw='{"name": "raw", "description": "x", "tools": {"orders_fetch": {"operation": "orders.fetch"}, "orders_fetch": {"operation": "orders.fetch"}}}')
    codes = _codes(root)
    assert ("error", "unknown_tool_ref") in codes
    assert ("error", "unknown_tool_operation") in codes      # orders has no soft_delete
    assert ("error", "tool_module_not_enabled") in codes     # payments is not enabled
    assert ("error", "duplicate_mcp_server") in codes
    assert ("error", "schema_pattern") in codes
    assert ("error", "invalid_json") in codes                # the duplicate key


def test_files_without_the_mcp_module_are_a_warning(tmp_path):
    root = _project(tmp_path, modules=())
    assert _codes(root) == [("warning", "mcp_without_mcp_module")]


def test_too_many_tools(tmp_path, monkeypatch):
    from kirak.validation import mcp as mcp_checks

    monkeypatch.setattr(mcp_checks, "MANY_TOOLS", 1)
    root = _project(tmp_path, servers=[{**SUPPORT, "tools": {"orders_fetch": {"operation": "orders.fetch"}, "orders_count": {"operation": "orders.count"}}}])
    assert _codes(root) == [("warning", "too_many_mcp_tools")]


def test_a_draft_replaces_the_file(tmp_path):
    root = _project(tmp_path)
    draft = {**SUPPORT, "tools": {"orders_explode": {"operation": "orders.explode"}}}
    assert _codes(root, overrides={"mcp:s0": draft}) == [("error", "unknown_tool_operation")]


def test_the_cli_checks_mcp_files(tmp_path):
    from typer.testing import CliRunner
    from kirak.cli import _app

    root = _project(tmp_path, servers=[{**SUPPORT, "tools": {"customers_fetch": {"operation": "customers.fetch"}}}])
    result = CliRunner().invoke(_app, ["validate", "mcp", "--json", "--dir", str(root)])
    data = json.loads(result.output)
    assert result.exit_code == 1
    assert data["data"]["checked"] == ["mcp"]
    assert [p["code"] for p in data["problems"]] == ["unknown_tool_ref"]

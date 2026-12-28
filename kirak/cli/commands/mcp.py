# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
kirak mcp -- the app's own MCP servers (mcp/*.json).

    kirak mcp inspect <name>   one server's tools as a client lists them, what that list costs
                               in a model's context, and client config to paste
    kirak mcp oauth-client add <name> --redirect-uri <url>
                               add an OAuth client to the database, for an app whose
                               mcp.oauth.registration is closed

inspect reads only the project's files, like `kirak validate`: no project code is imported, so
Python tools (@kirak.mcp("<name>").tool) are not listed.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import math
from pathlib import Path
from typing import Any, Dict, List, Optional

import typer

from kirak.cli import output
from kirak.cli.project import developer_redactor, require_project_root
from kirak.core.module_check import module_exists
from kirak.core.problems import UsageError, error, has_errors, warning

MCP_SERVER_NOT_FOUND = "mcp_server_not_found"
MCP_BASE_URL_NOT_SET = "mcp_base_url_not_set"
MODULE_NOT_INSTALLED = "module_not_installed"

# Present in the MCP SDK v2 only (as kirak/mcp/__init__.py checks).
_SDK_MODULE = "mcp.server.mcpserver"
# A rough average for JSON with English text; real tokenizers differ by model.
CHARS_PER_TOKEN = 4
LOCAL_URL = "http://localhost:8000"
# The environment variable the client config reads the credential from.
TOKEN_ENV = "KIRAK_MCP_TOKEN"
GUEST = "Guest"
DESCRIPTION_SHOWN = 72

OAUTH_CLIENT_INVALID = "oauth_client_invalid"

app = typer.Typer(help="The app's own MCP servers (mcp/*.json).", no_args_is_help=True)
oauth_client_app = typer.Typer(help="OAuth clients of the MCP servers.", no_args_is_help=True)
app.add_typer(oauth_client_app, name="oauth-client")


def _server_url(manifest: Dict[str, Any], name: str) -> str:
    from kirak.catalog.specs.mcp import path_prefix

    routes = manifest.get("routes") if isinstance(manifest.get("routes"), dict) else {}
    prefixes = routes.get("module_prefixes") if isinstance(routes.get("module_prefixes"), dict) else {}
    base_url = str(manifest.get("base_url") or LOCAL_URL).rstrip("/")
    return f"{base_url}{path_prefix(prefixes)}/{name}/"


def client_configs(name: str, url: str, needs_token: bool) -> List[Dict[str, str]]:
    """Config for common MCP clients, the credential read from TOKEN_ENV (none for a Guest server)."""
    bearer = f"Bearer ${{{TOKEN_ENV}}}"
    claude = f"claude mcp add --transport http {name} {url}"
    if needs_token:
        claude += f' --header "Authorization: {bearer}"'

    def server_json(extra: Dict[str, Any], env_ref: str) -> Dict[str, Any]:
        entry: Dict[str, Any] = {**extra, "url": url}
        if needs_token:
            entry["headers"] = {"Authorization": f"Bearer {env_ref}"}
        return entry

    grok_build = {"mcpServers": {name: server_json({}, f"${{env:{TOKEN_ENV}}}")}}
    vscode = {"servers": {name: server_json({"type": "http"}, f"${{env:{TOKEN_ENV}}}")}}
    codex = f'[mcp_servers.{name}]\nurl = "{url}"'
    if needs_token:
        codex += f'\nbearer_token_env_var = "{TOKEN_ENV}"'
    return [
        {"client": "Claude Code", "where": "shell", "config": claude},
        {"client": "Grok Build", "where": ".cursor/mcp.json", "config": json.dumps(grok_build, indent=2)},
        {"client": "VS Code", "where": ".vscode/mcp.json", "config": json.dumps(vscode, indent=2)},
        {"client": "Codex", "where": "~/.codex/config.toml", "config": codex},
    ]


def inspect_facts(name: str, directory: Optional[str] = None) -> output.Result:
    """What `kirak mcp inspect` reports (data, problems)."""
    root = require_project_root(directory)
    if importlib.util.find_spec("mcp") is None or not module_exists(_SDK_MODULE):
        raise UsageError(MODULE_NOT_INSTALLED, 'kirak mcp inspect needs the MCP SDK v2: pip install "kirak[mcp]"')
    from mcp import types

    from kirak.mcp.definitions import check_servers
    from kirak.mcp.tools import build_tools
    from kirak.validation import mcp_project_files

    manifest, models, entries, problems = mcp_project_files(root)
    modules = [str(m).lower().strip() for m in manifest.get("modules") or []]
    servers, found = check_servers(entries, models, modules)
    problems = problems + found
    server = next((s for s in servers if s.name == name), None)
    # check_servers still returns a server with errors (startup refuses to start instead).
    if server is not None and has_errors([p for p in problems if p.file == server.file]):
        server = None
    if server is None:
        declared = sorted(d["name"] for _, d in entries if isinstance(d, dict) and isinstance(d.get("name"), str))
        reason = ("its file has errors (see below, or run `kirak validate mcp`)" if name in declared
                  else f"servers in mcp/: {', '.join(declared) or 'none'}")
        message = f"No MCP server '{name}' to inspect: {reason}"
        if not problems:
            raise UsageError(MCP_SERVER_NOT_FOUND, message)
        return None, problems + [error(MCP_SERVER_NOT_FOUND, message)]

    tools = build_tools(list(server.tools), [], models)
    listed = types.ListToolsResult(tools=[t.definition for t in tools.values()]).model_dump(
        mode="json", by_alias=True, exclude_none=True)
    text = json.dumps(listed, separators=(",", ":"))
    if not manifest.get("base_url"):
        problems.append(warning(MCP_BASE_URL_NOT_SET, (
            f"base_url is not set in kirak.json, so the server URL assumes {LOCAL_URL}; clients need the "
            "app's public URL"), "kirak.json", "base_url"))
    url = _server_url(manifest, name)
    return {
        "name": server.name,
        "description": server.description,
        "instructions": server.instructions,
        "file": server.file,
        "access": server.access,
        "roles": list(server.roles) or None,
        "url": url,
        "tools": listed["tools"],
        "requires_confirmation": [n for n, t in tools.items() if t.requires_confirmation],
        "tool_list_bytes": len(text.encode("utf-8")),
        "tool_list_tokens_estimate": math.ceil(len(text) / CHARS_PER_TOKEN),
        "python_tools_listed": False,
        "clients": client_configs(server.name, url, needs_token=server.access != GUEST),
    }, problems


def _tool_flags(tool: Dict[str, Any], confirmation: List[str]) -> str:
    hints = tool.get("annotations") or {}
    flags = []
    if hints.get("readOnlyHint"):
        flags.append("read-only")
    if hints.get("destructiveHint"):
        flags.append("destructive")
    if tool["name"] in confirmation:
        flags.append("confirmation")
    return ", ".join(flags)


def _render(data: Dict[str, Any]) -> str:
    lines = [
        f"MCP server '{data['name']}' ({data['file']}) -- {data['description']}",
        f"URL:     {data['url']}",
        f"Access:  {data['access']}" + (f" (roles: {', '.join(data['roles'])})" if data["roles"] else ""),
        f"Tools:   {len(data['tools'])} -- about {data['tool_list_tokens_estimate']:,} tokens of a model's context "
        f"({data['tool_list_bytes']:,} bytes of tools/list)",
        "",
    ]
    width = max((len(t["name"]) for t in data["tools"]), default=0)
    for tool in data["tools"]:
        description = " ".join((tool.get("description") or "").split())
        if len(description) > DESCRIPTION_SHOWN:
            description = description[:DESCRIPTION_SHOWN - 3] + "..."
        flags = _tool_flags(tool, data["requires_confirmation"])
        lines.append(f"  {tool['name']:<{width}}  {description}" + (f"  [{flags}]" if flags else ""))
    lines += [
        "",
        f"Python tools (@kirak.mcp(\"{data['name']}\").tool) are not listed: the app's code registers them,",
        "and this command does not import it. Full definitions (input and output schemas): add --json.",
        "",
        "Client config" + ("" if data["access"] == GUEST else f" (set {TOKEN_ENV} to a JWT or an API key)") + ":",
    ]
    for client in data["clients"]:
        lines.append(f"  {client['client']} ({client['where']}):")
        lines += [f"    {line}" for line in client["config"].splitlines()]
    return "\n".join(lines)


@app.command("inspect")
def inspect_command(
    name: str = typer.Argument(..., help="The server's name (its file's \"name\")."),
    as_json: bool = typer.Option(False, "--json", help=output.JSON_OPTION_HELP),
    directory: Optional[str] = typer.Option(None, "--dir", "-d", help=output.DIR_OPTION_HELP),
) -> None:
    """Show one MCP server's tools as a client lists them, their size in a model's context, and
    config for Claude Code, Grok Build, VS Code and Codex."""
    start = Path(directory) if directory else None
    output.run(
        "mcp inspect",
        as_json,
        lambda: inspect_facts(name, directory),
        _render,
        lambda: developer_redactor(start),
    )


async def _store_client(name: str, redirect_uris: List[str], uri: Optional[str]) -> str:
    from kirak.auth.oauth_server import clients
    from kirak.core.builtin_models import load_builtin_models
    from kirak.core.database.factory import create_database_driver, get_database_config
    from kirak.core.engine import CrudEngine

    config = get_database_config()
    driver = create_database_driver(config["type"], config)
    await driver.connect()
    try:
        engine = CrudEngine(models=load_builtin_models([], {}), db_pool=driver, auth=None)
        return await clients.add_client(engine, name, redirect_uris, uri, clients.ADDED_BY_ADMIN)
    finally:
        await driver.disconnect()


def add_client_facts(name: str, redirect_uris: List[str], uri: Optional[str]) -> output.Result:
    """Add the client (data, problems)."""
    require_project_root(None)
    from kirak.auth.oauth_server import clients
    from kirak.auth.oauth_server.protocol import OAuthError

    name = " ".join(name.split())
    if not 0 < len(name) <= clients.MAX_NAME_LENGTH:
        raise UsageError(OAUTH_CLIENT_INVALID, f"The name must have 1 to {clients.MAX_NAME_LENGTH} characters")
    if uri and clients.website_url(uri) is None:
        raise UsageError(OAUTH_CLIENT_INVALID, "--uri must be an https URL")
    try:
        redirect_uris = clients.check_redirect_uris(redirect_uris)
    except OAuthError as exc:
        raise UsageError(OAUTH_CLIENT_INVALID, exc.description) from exc
    client_id = asyncio.run(_store_client(name, redirect_uris, uri))
    return {"client_id": client_id, "name": name, "uri": uri, "redirect_uris": redirect_uris}, []


def _render_client(data: Dict[str, Any]) -> str:
    return (f"Added OAuth client '{data['name']}'.\n"
            f"Client ID: {data['client_id']}\n"
            "It has no secret: enter the client ID in the MCP client and leave the secret empty.")


@oauth_client_app.command("add")
def oauth_client_add_command(
    name: str = typer.Argument(..., help="The name users see when they approve it."),
    redirect_uri: List[str] = typer.Option(..., "--redirect-uri", help=(
        "Where the client takes the user after the sign-in; repeat it for more. https, http on localhost "
        "(any port matches), or an installed app's scheme.")),
    uri: Optional[str] = typer.Option(None, "--uri", help="The client's website, shown to users."),
    as_json: bool = typer.Option(False, "--json", help=output.JSON_OPTION_HELP),
) -> None:
    """Add an OAuth client to the project's database and print its client ID. Needed when
    mcp.oauth.registration is closed."""
    output.run("mcp oauth-client add", as_json, lambda: add_client_facts(name, redirect_uri, uri), _render_client,
               lambda: developer_redactor(None))

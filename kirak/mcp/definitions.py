# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
MCP server files (mcp/*.json): reading and checking them, without the MCP SDK, so
`kirak validate` can check them where the SDK is not installed.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, List, Mapping, Optional, Sequence, Tuple

from kirak import schemas
from kirak.core.problems import Problem, error
from kirak.core.tool_declarations import ToolDeclaration, loads_config, parse_tools, tool_problems

SCHEMA = "mcp"
DEFAULT_ACCESS = "User"
DEFAULT_RATE_LIMIT_PER_MINUTE = 60

INVALID_JSON = "invalid_json"
DUPLICATE_MCP_SERVER = "duplicate_mcp_server"
UNKNOWN_MCP_SERVER = "unknown_mcp_server"


@dataclass(frozen=True)
class ServerDefinition:
    """One MCP server, as its file declares it."""

    name: str
    description: str
    file: str                                # relative to the project root
    instructions: Optional[str] = None
    access: str = DEFAULT_ACCESS
    roles: Tuple[str, ...] = ()              # empty: any role `access` allows
    rate_limit_per_minute: int = DEFAULT_RATE_LIMIT_PER_MINUTE
    tools: Tuple[ToolDeclaration, ...] = ()


def _schema_problems(data: Any, file: str) -> List[Problem]:
    from kirak.validation.models import schema_code

    errors = sorted(schemas.iter_errors(SCHEMA, data), key=lambda e: list(map(str, e.absolute_path)))
    problems = []
    for e in errors:
        path = schemas.error_path(e)
        problems.append(error(schema_code(e.validator), schemas.describe_error(e), file,
                              "" if path == "root" else path))
    return problems


# A server file as loaded: (file relative to the project root, its data), or the data None
# when the file could not be read (its problems are reported where it was read).
ServerEntry = Tuple[str, Any]


def read_server_entries(servers_dir: Path, root: Path) -> Tuple[List[ServerEntry], List[Problem]]:
    """Every *.json in servers_dir, read so a JSON key written twice is an error rather than
    silently dropped."""
    entries: List[ServerEntry] = []
    problems: List[Problem] = []
    for path in sorted(servers_dir.glob("*.json")) if servers_dir.is_dir() else []:
        file = path.relative_to(root).as_posix() if path.is_relative_to(root) else str(path)
        try:
            entries.append((file, loads_config(path.read_text(encoding="utf-8-sig"))))
        except (OSError, ValueError) as e:
            problems.append(error(INVALID_JSON, f"{file}: {e}", file))
    return entries, problems


def parse_server(data: Any, file: str) -> Tuple[Optional[ServerDefinition], List[Problem]]:
    """The server a file's data declares, or None with the problems that stop it loading."""
    problems = _schema_problems(data, file)
    if problems:
        return None, problems
    data = schemas.strip_schema_key(data)
    return ServerDefinition(
        name=data["name"],
        description=data["description"],
        file=file,
        instructions=data.get("instructions"),
        access=data.get("access", DEFAULT_ACCESS),
        roles=tuple(data.get("roles") or ()),
        rate_limit_per_minute=data.get("rate_limit_per_minute", DEFAULT_RATE_LIMIT_PER_MINUTE),
        tools=tuple(parse_tools(data.get("tools") or {})),
    ), []


def check_servers(
    entries: Iterable[ServerEntry], models: Mapping[str, Any], modules: Iterable[str],
    function_tools: Optional[Mapping[str, Sequence[str]]] = None, servers_dir_name: str = "mcp",
) -> Tuple[List[ServerDefinition], List[Problem]]:
    """The servers the entries declare, and every problem with them: schema, duplicate names,
    tools whose operation names no callable operation of this app, and -- given function_tools, the
    Python tool names registered per server -- a Python tool on a server no file declares or
    with a name a declared tool also uses."""
    function_tools = function_tools or {}
    servers: List[ServerDefinition] = []
    problems: List[Problem] = []
    modules = list(modules)
    seen: dict = {}
    for file, data in entries:
        server, found = parse_server(data, file)
        problems.extend(found)
        if server is None:
            continue
        if server.name in seen:
            problems.append(error(DUPLICATE_MCP_SERVER, f"MCP server '{server.name}' is also declared in "
                                  f"{seen[server.name]}", file, "name"))
            continue
        seen[server.name] = file
        problems.extend(tool_problems(list(server.tools), models, modules, file,
                                      other_names=function_tools.get(server.name, ()),
                                      context="mcp"))
        servers.append(server)
    for name in sorted(set(function_tools) - set(seen)):
        problems.append(error(UNKNOWN_MCP_SERVER, f"Python tools are registered on MCP server '{name}' "
                              f"({', '.join(function_tools[name])}), but no file in "
                              f"{servers_dir_name}/ declares it"))
    return servers, problems


def load_servers(
    servers_dir: Path, root: Path, models: Mapping[str, Any], modules: Iterable[str],
    function_tools: Optional[Mapping[str, Sequence[str]]] = None,
) -> Tuple[List[ServerDefinition], List[Problem]]:
    """read_server_entries() then check_servers(): what startup runs."""
    entries, problems = read_server_entries(servers_dir, root)
    servers, found = check_servers(entries, models, modules, function_tools, servers_dir.name)
    return servers, problems + found

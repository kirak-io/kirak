# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""MCP module: MCP servers declared in mcp/*.json."""
from typing import Mapping

from kirak.catalog.types import ModuleSpec

# The directory, relative to the project root, that holds one JSON file per MCP server.
SERVERS_DIR = "mcp"
# Every server is served below this path, /mcp/<name>/, unless kirak.json
# routes.module_prefixes moves it.
PATH_PREFIX = "/mcp"


def path_prefix(module_prefixes: Mapping[str, str]) -> str:
    """The path the servers are under: routes.module_prefixes["mcp"], else /mcp."""
    return module_prefixes.get("mcp") or PATH_PREFIX

MODULE = ModuleSpec(
    name="mcp",
    summary="MCP servers for AI agents, one JSON file each in mcp/: the Kirak operations each server "
            "offers as tools, who may connect, and a rate limit. Served at /mcp/<name>/ (or the "
            "routes.module_prefixes path) over Streamable HTTP.",
    pip_extra="mcp",
    install_check="mcp.server.mcpserver",
    manifest_section="mcp",
    api_notes=(
        "Each server is an MCP endpoint at `/mcp/<name>/` (Streamable HTTP, MCP 2026-07-28), for MCP "
        "clients rather than plain HTTP calls.",
        "Authenticate with `Authorization: Bearer <access token or API key>`; "
        "every tool runs as the caller, under the models' access rules. With `mcp.oauth` enabled, an MCP "
        "client that gets a 401 can sign the user in with OAuth instead.",
    ),
)

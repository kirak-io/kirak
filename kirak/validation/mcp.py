# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Checks of MCP server files (mcp/*.json) for `kirak validate`: everything startup checks
(kirak.mcp.definitions), plus what startup does not report.

Python tools (@kirak.mcp("<name>").tool) are registered by the app's code, which validate
never imports: a clash between one and a file's tool is reported at startup only.
"""
from __future__ import annotations

from typing import Any, Iterable, List, Mapping, Tuple

from kirak.core.problems import Problem, warning

MCP_MODULE = "mcp"
MCP_WITHOUT_MCP_MODULE = "mcp_without_mcp_module"
TOO_MANY_MCP_TOOLS = "too_many_mcp_tools"
# Past this, models pick the wrong tool more often: split the server by audience instead.
MANY_TOOLS = 30


def check_mcp_servers(
    entries: Iterable[Tuple[str, Any]], models: Mapping[str, Any], enabled_modules: Iterable[str],
) -> List[Problem]:
    from kirak.mcp.definitions import check_servers

    entries = list(entries)
    enabled = list(enabled_modules)
    servers, problems = check_servers(entries, models, enabled)
    if entries and MCP_MODULE not in enabled:
        problems.append(warning(MCP_WITHOUT_MCP_MODULE, (
            f"{len(entries)} file(s) in mcp/ but the mcp module is not enabled: add \"mcp\" to "
            "modules in kirak.json, or the servers are not served"
        ), entries[0][0]))
    for server in servers:
        if len(server.tools) > MANY_TOOLS:
            problems.append(warning(TOO_MANY_MCP_TOOLS, (
                f"MCP server '{server.name}' offers {len(server.tools)} tools; past {MANY_TOOLS}, models "
                "choose the wrong tool more often -- split it into servers per audience"
            ), server.file, "tools"))
    return problems

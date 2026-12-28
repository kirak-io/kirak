# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
kirak dev -- tools that run on a developer's machine.

    kirak dev mcp    the dev MCP server, started by a coding tool over stdio
"""

from __future__ import annotations

import importlib.util
from typing import List, Optional

import typer

from kirak.cli import output
from kirak.cli.mcp_dev import FEATURES
from kirak.core.module_check import module_exists

MCP_PACKAGE = "mcp"
# Present in mcp 2.x only; mcp 1.x has FastMCP instead, which this server no longer uses.
MCP_SERVER_MODULE = "mcp.server.mcpserver"
INSTALL_HINT = 'The dev MCP server needs the mcp package, version 2: pip install "kirak[dev-mcp]"'

app = typer.Typer(help="Tools that run on a developer's machine.", no_args_is_help=True)


def _parse_features(value: Optional[str]) -> List[str]:
    if value is None:
        return list(FEATURES)
    names = [name.strip() for name in value.split(",") if name.strip()]
    unknown = [name for name in names if name not in FEATURES]
    if not names or unknown:
        typer.echo(f"Unknown --features value '{value}'. Choose from: {', '.join(FEATURES)}", err=True)
        raise typer.Exit(output.EXIT_USAGE)
    return names


@app.command("mcp")
def dev_mcp(
    features: Optional[str] = typer.Option(
        None, "--features",
        help=f"Comma-separated tool groups to offer: {', '.join(FEATURES)}. Default: all.",
    ),
    read_only: bool = typer.Option(
        False, "--read-only", help="Offer only the tools that change nothing (no deploy, login, env push or fmt).",
    ),
) -> None:
    """Start the dev MCP server on stdio, for coding agents (Claude Code, Codex, Copilot, ...).
    A coding tool starts this command itself; it opens no port."""
    selected = _parse_features(features)
    if importlib.util.find_spec(MCP_PACKAGE) is None or not module_exists(MCP_SERVER_MODULE):
        typer.echo(INSTALL_HINT, err=True)
        raise typer.Exit(output.EXIT_USAGE)
    from kirak.cli.mcp_dev import serve

    serve(selected, read_only)

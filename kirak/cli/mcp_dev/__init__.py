# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
The dev MCP server: `kirak dev mcp`.

Runs on a developer's machine. A coding tool (Claude Code, Codex, ...) starts it as a child
process and talks MCP over its stdin/stdout -- no port is opened. Its tools give the coding
agent the same facts and checks as the `kirak ... --json` commands, plus the deploy
operations; `--read-only` and `--features` choose which tools it offers.

Not the runtime MCP module (kirak/mcp/), which an app serves to its own users. The two share
no code, command, extra or configuration. Needs the `kirak[dev-mcp]` extra.
"""

from typing import Optional, Sequence

# Tool groups for `kirak dev mcp --features`
FEATURE_FACTS = "facts"
FEATURE_DEBUG = "debug"
FEATURE_DEPLOY = "deploy"
FEATURES = (FEATURE_FACTS, FEATURE_DEBUG, FEATURE_DEPLOY)


def serve(features: Optional[Sequence[str]] = None, read_only: bool = False) -> None:
    """Run the server on stdio until the coding tool closes it."""
    from kirak.cli.mcp_dev.server import build_server
    build_server(features or FEATURES, read_only).run("stdio")


__all__ = ["FEATURES", "serve"]

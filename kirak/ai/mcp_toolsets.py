# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""KirakMCPToolset -- AbstractToolset wrapper that connects to one MCP server per agent run.

One connection is opened in __aenter__ (after for_run resolves the caller's token) and
closed in __aexit__. All turns within a multi-turn run share the same connection because
for_run_step is not overridden (inherits the default that returns self).

Internal to Kirak: not part of the public API (docs/reference/api-stability.md),
so it may change in any release.
"""
from __future__ import annotations

import os
from typing import Any, Optional

from pydantic_ai.toolsets import AbstractToolset


def _require_fastmcp(name: str) -> None:
    try:
        from pydantic_ai.mcp import MCPToolset as _  # noqa: F401
    except ImportError:
        raise ImportError(
            f"Toolset '{name}' requires the FastMCP client. "
            "Install it with: pip install 'kirak[ai-mcp]'"
        )


def resolve_static_token(name: str) -> str:
    """Read KIRAK_AI_TOOLSET_{NAME}_TOKEN from the environment for an external MCP server."""
    return os.environ.get(f"KIRAK_AI_TOOLSET_{name.upper()}_TOKEN", "")


class KirakMCPToolset(AbstractToolset):
    """Wraps pydantic-ai MCPToolset with per-run token injection.

    For Kirak-own servers (url points to /mcp/<name>/), the caller's bearer token
    is read from KirakDeps.bearer_token at the start of each run via for_run().
    For external servers a static token resolved at startup is used for every run.

    Connection lifecycle: one TCP connection per agent run, opened in __aenter__
    and closed in __aexit__, shared across all turns of that run.
    """

    def __init__(self, name: str, url: str, static_token: Optional[str]) -> None:
        self._name = name
        self._url = url
        # None means Kirak-own: token is captured per-run from KirakDeps.bearer_token.
        # A string (including "") is the static token for an external server.
        self._static_token = static_token
        self._resolved_token: str = ""
        self._inner = None

    @property
    def id(self) -> Optional[str]:
        return self._name

    async def for_run(self, ctx: Any) -> "KirakMCPToolset":
        """Return a per-run copy with the caller's token resolved once for the whole run."""
        token = self._static_token if self._static_token is not None else ctx.deps.bearer_token
        copy = KirakMCPToolset.__new__(KirakMCPToolset)
        copy._name = self._name
        copy._url = self._url
        copy._static_token = self._static_token
        copy._resolved_token = token
        copy._inner = None
        return copy

    # for_run_step intentionally not overridden: inherits AbstractToolset default
    # which returns self, reusing the same connected instance for every LLM turn.

    async def __aenter__(self) -> "KirakMCPToolset":
        _require_fastmcp(self._name)
        from pydantic_ai.mcp import MCPToolset
        self._inner = MCPToolset(
            self._url,
            auth=self._resolved_token if self._resolved_token else None,
            cache_tools=True,
            # Without an id, pydantic-ai labels the server by its host, which Kirak's own
            # servers all share.
            id=self._name,
            # A Kirak-own server's instructions come from the app's mcp/<name>.json. An external
            # server's would put text the app does not control into the system prompt.
            include_instructions=self._static_token is None,
        )
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, *args: Any) -> None:
        if self._inner is not None:
            await self._inner.__aexit__(*args)
            self._inner = None

    async def get_tools(self, ctx: Any) -> dict:
        if self._inner is None:
            return {}
        return await self._inner.get_tools(ctx)

    async def get_instructions(self, ctx: Any) -> Any:
        if self._inner is None:
            return None
        return await self._inner.get_instructions(ctx)

    async def get_tool_for_tool_def(self, tool_def: Any, ctx: Any) -> Any:
        if self._inner is None:
            raise KeyError(tool_def.name)
        return await self._inner.get_tool_for_tool_def(tool_def, ctx)

    async def call_tool(self, name: str, tool_args: dict, ctx: Any, tool: Any) -> Any:
        assert self._inner is not None, f"Toolset '{self._name}' called outside of a run"
        return await self._inner.call_tool(name, tool_args, ctx, tool)

    def apply(self, visitor: Any) -> None:
        if self._inner is not None:
            self._inner.apply(visitor)
        else:
            super().apply(visitor)

    def visit_and_replace(self, visitor: Any) -> AbstractToolset:
        if self._inner is None:
            return super().visit_and_replace(visitor)
        new = KirakMCPToolset.__new__(KirakMCPToolset)
        new._name = self._name
        new._url = self._url
        new._static_token = self._static_token
        new._resolved_token = self._resolved_token
        new._inner = self._inner.visit_and_replace(visitor)
        return new

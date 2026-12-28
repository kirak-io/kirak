# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Kirak-native tool resolver -- maps tool declarations to RunContext-aware functions."""

from typing import Any, Dict, Mapping, Tuple

from pydantic_ai import RunContext

from ..catalog.assemble import find_operation
from ..core.error_response import create_error_response
from ..core.exceptions import KirakException
from ..core.operation_refs import run_operation
from ..core.tool_declarations import ToolDeclaration, tool_info
from .deps import KirakDeps
from .exceptions import AIConfigurationError


def make_native_tool(
    declaration: ToolDeclaration,
    models: Mapping[str, Any],
) -> Tuple[Any, Dict[str, Any]]:
    """Return (fn, schema) for a native tool declaration.

    fn is a RunContext[KirakDeps]-aware async function whose name and docstring
    are set from the declaration and the operation's catalog description. schema
    is the JSON Schema pydantic-ai presents to the LLM so it knows what arguments
    to provide when calling the tool. Both are derived using the same source as
    the MCP server uses for tool definitions.
    """
    ref = declaration.operation
    # kirak validate reports this as tool_not_callable; the loader does not run that check.
    spec = find_operation(ref)
    if spec is not None and not spec.tool_safe:
        raise AIConfigurationError(f"'{ref}' cannot be a tool: it handles credentials or is not "
                                   "called with JSON arguments")
    description, schema = tool_info(declaration, models)

    async def native_tool(ctx: RunContext[KirakDeps], **kwargs):
        kirak = ctx.deps.kirak
        try:
            call_params = dict(kwargs)
            if declaration.fixed:
                if ref == "graphql":
                    call_params = {"query": declaration.fixed["query"], "variables": call_params}
                else:
                    call_params.update(declaration.fixed)
            return await run_operation(kirak, ref, call_params, ctx.deps.current_user, ctx.deps.client_ip or None)
        except KirakException as e:
            # A permission / validation / not-found error is feedback the model can react
            # to, not a reason to abort the whole run. Return the standard error envelope
            # (the same shape the operation returns on success) so the model reads and
            # acts on it -- as the MCP server does for its tools (kirak/mcp/tools.py).
            # Non-Kirak exceptions (a bug, an unresolvable ref) still propagate and end the
            # run: the model cannot act on them and retrying cannot help.
            return create_error_response(e)

    native_tool.__name__ = declaration.name.replace(".", "_").lower()
    native_tool.__doc__ = description
    return native_tool, schema

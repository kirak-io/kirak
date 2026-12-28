# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Python tools: functions a server offers besides the operations its file lists.

    async def on_kirak_ready(kirak):
        @kirak.mcp("support").tool(requires_confirmation=True)
        async def issue_voucher(order_id: str, amount: float) -> dict:
            \"\"\"Issue a store voucher for an order.\"\"\"
            return await kirak.create("vouchers", {...})

The input schema comes from the signature (type hints and defaults), the description from
the docstring. The function runs as the caller: Kirak calls inside it (kirak.fetch,
kirak.graphql, ...) apply the caller's access rules, and get_user_context() returns them.
"""
from __future__ import annotations

import inspect
import re
import typing
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

from pydantic import BaseModel, ConfigDict, create_model

# Same rule as a declared tool's name (kirak/schemas/tools.schema.json).
TOOL_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


@dataclass(frozen=True)
class FunctionTool:
    server: str
    name: str
    function: Callable[..., Any]
    description: str
    input_schema: Dict[str, Any]
    arguments: type                      # pydantic model that validates and converts the arguments
    requires_confirmation: bool = False
    timeout: Optional[float] = None
    read_only: bool = False
    destructive: bool = False


def _summary(function: Callable[..., Any]) -> str:
    doc = inspect.getdoc(function) or ""
    return doc.split("\n\n")[0].strip()


def arguments_model(function: Callable[..., Any], name: str) -> type:
    """A pydantic model of the function's parameters; unknown arguments are refused."""
    hints = typing.get_type_hints(function)
    fields: Dict[str, Any] = {}
    for parameter in inspect.signature(function).parameters.values():
        if parameter.kind in (parameter.VAR_POSITIONAL, parameter.VAR_KEYWORD):
            raise TypeError(f"MCP tool '{name}': *args and **kwargs cannot be tool arguments")
        default = ... if parameter.default is parameter.empty else parameter.default
        fields[parameter.name] = (hints.get(parameter.name, Any), default)
    return create_model(f"{name}_arguments", __config__=ConfigDict(extra="forbid"), **fields)


def function_tool(server: str, function: Callable[..., Any], *, name: Optional[str] = None,
                  description: Optional[str] = None, requires_confirmation: bool = False,
                  timeout: Optional[float] = None, read_only: bool = False,
                  destructive: bool = False) -> FunctionTool:
    tool_name = name or function.__name__
    if not TOOL_NAME.match(tool_name):
        raise ValueError(f"MCP tool name '{tool_name}' must be 1 to 64 letters, digits, _ or -")
    model = arguments_model(function, tool_name)
    schema = model.model_json_schema()
    schema.pop("title", None)
    return FunctionTool(
        server=server,
        name=tool_name,
        function=function,
        description=description or _summary(function) or tool_name,
        input_schema=schema,
        arguments=model,
        requires_confirmation=requires_confirmation,
        timeout=timeout,
        read_only=read_only,
        destructive=destructive,
    )


async def invoke(tool: FunctionTool, arguments: Dict[str, Any]) -> Any:
    """Validate and convert the arguments, then call the function (a sync one in a thread)."""
    import asyncio

    parsed: BaseModel = tool.arguments.model_validate(arguments)
    values = {field: getattr(parsed, field) for field in type(parsed).model_fields}
    if inspect.iscoroutinefunction(tool.function):
        return await tool.function(**values)
    return await asyncio.to_thread(tool.function, **values)


class ServerTools:
    """kirak.mcp("<server>"): registers Python tools on one server."""

    def __init__(self, registry: Dict[str, Dict[str, FunctionTool]], server: str):
        self._registry = registry
        self._server = server

    def tool(self, function: Optional[Callable[..., Any]] = None, **options: Any) -> Any:
        """@kirak.mcp("support").tool, or .tool(name=..., description=..., requires_confirmation=...,
        timeout=..., read_only=..., destructive=...)."""
        def register(fn: Callable[..., Any]) -> Callable[..., Any]:
            tool = function_tool(self._server, fn, **options)
            tools = self._registry.setdefault(self._server, {})
            if tool.name in tools:
                raise ValueError(f"MCP server '{self._server}' already has a Python tool named '{tool.name}'")
            tools[tool.name] = tool
            return fn

        return register(function) if function is not None else register

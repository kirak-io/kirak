# SPDX-License-Identifier: Apache-2.0
"""Python tools: @kirak.mcp("<server>").tool."""
import asyncio
from typing import List, Optional

import pytest

pytest.importorskip("mcp.server.mcpserver")

from kirak.core.context import get_user_context  # noqa: E402
from tests.test_mcp.conftest import SUPPORT, USER, as_caller, mcp_client, running  # noqa: E402


def _register(kirak):
    @kirak.mcp("support").tool
    async def order_summary(order_id: int, include_items: bool = False) -> dict:
        """One order and its customer, in one call.

        Longer notes for developers are not sent to the model."""
        return {"order_id": order_id, "include_items": include_items, "caller": get_user_context()}

    @kirak.mcp("support").tool(name="tag_count", read_only=True)
    def count_tags(tags: List[str], limit: Optional[int] = None) -> int:
        return len(tags[:limit] if limit else tags)

    @kirak.mcp("support").tool(requires_confirmation=True, destructive=True)
    async def close_account(user_id: int) -> dict:
        """Close a customer's account."""
        return {"closed": user_id}

    @kirak.mcp("support").tool(timeout=0.05)
    async def slow() -> dict:
        """Takes too long."""
        await asyncio.sleep(1)
        return {}


async def test_python_tools_are_listed_with_schemas_from_their_signature(make_app):
    kirak, app = await make_app(setup=_register)
    async with running(kirak), mcp_client(app) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    summary = tools["order_summary"]
    assert summary.description == "One order and its customer, in one call."
    assert summary.input_schema["required"] == ["order_id"]
    assert summary.input_schema["properties"]["order_id"]["type"] == "integer"
    assert summary.input_schema["properties"]["include_items"]["default"] is False
    assert tools["tag_count"].annotations.read_only_hint is True
    assert tools["close_account"].annotations.destructive_hint is True
    assert "orders_fetch" in tools  # the file's tools are still there


async def test_a_python_tool_runs_as_the_caller(make_app, monkeypatch):
    kirak, app = await make_app(setup=_register)
    as_caller(monkeypatch, {"data": USER, "status_code": 200})
    async with running(kirak), mcp_client(app) as client:
        result = await client.call_tool("order_summary", {"order_id": 5})
        count = await client.call_tool("tag_count", {"tags": ["a", "b", "c"], "limit": 2})
    assert result.structured_content == {"order_id": 5, "include_items": False, "caller": USER}
    assert count.structured_content == {"result": 2}


async def test_arguments_timeout_and_confirmation(make_app):
    kirak, app = await make_app(setup=_register)
    async with running(kirak), mcp_client(app, answer=True) as client:
        wrong = await client.call_tool("order_summary", {"order_id": "five"})
        extra = await client.call_tool("order_summary", {"order_id": 5, "x": 1})
        slow = await client.call_tool("slow", {})
        close = await client.call_tool("close_account", {"user_id": 1})
    assert wrong.is_error and wrong.structured_content["error"] == "INVALID_ARGUMENTS"
    assert extra.is_error and extra.structured_content["error"] == "INVALID_ARGUMENTS"
    assert slow.is_error and slow.structured_content["error"] == "TOOL_TIMEOUT"
    assert close.structured_content == {"closed": 1}


async def test_a_python_tool_on_an_undeclared_server_stops_startup(make_app):
    from kirak.core.exceptions import ConfigurationError

    def setup(kirak):
        @kirak.mcp("billing").tool
        async def refund(order_id: int) -> dict:
            return {}

    with pytest.raises(ConfigurationError, match="registered on MCP server 'billing'"):
        await make_app(setup=setup)


async def test_a_name_used_by_a_declared_tool_stops_startup(make_app):
    from kirak.core.exceptions import ConfigurationError

    def setup(kirak):
        @kirak.mcp("support").tool
        async def orders_fetch() -> dict:
            return {}

    with pytest.raises(ConfigurationError, match="also used by a function tool"):
        await make_app(setup=setup)


def test_registration_errors():
    from kirak.mcp.functions import ServerTools

    tools = ServerTools({}, "support")

    async def ok() -> dict:
        return {}

    tools.tool(ok)
    with pytest.raises(ValueError, match="already has a Python tool named 'ok'"):
        tools.tool(ok)
    with pytest.raises(ValueError, match="must be 1 to 64 letters"):
        tools.tool(name="has space")(ok)

    def spread(*args) -> None:
        pass

    with pytest.raises(TypeError, match=r"\*args and \*\*kwargs"):
        tools.tool(spread)

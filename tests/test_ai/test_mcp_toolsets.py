# SPDX-License-Identifier: Apache-2.0
"""Unit tests for KirakMCPToolset and resolve_static_token."""

from types import SimpleNamespace

import pytest


class TestResolveStaticToken:
    def test_returns_empty_when_env_unset(self, monkeypatch):
        monkeypatch.delenv("KIRAK_AI_TOOLSET_GITHUB_TOKEN", raising=False)
        from kirak.ai.mcp_toolsets import resolve_static_token
        assert resolve_static_token("github") == ""

    def test_returns_value_from_env(self, monkeypatch):
        monkeypatch.setenv("KIRAK_AI_TOOLSET_GITHUB_TOKEN", "ghp_abc")
        from kirak.ai.mcp_toolsets import resolve_static_token
        assert resolve_static_token("github") == "ghp_abc"

    def test_name_is_uppercased_for_lookup(self, monkeypatch):
        monkeypatch.setenv("KIRAK_AI_TOOLSET_NOTION_TOKEN", "secret_x")
        from kirak.ai.mcp_toolsets import resolve_static_token
        assert resolve_static_token("notion") == "secret_x"
        assert resolve_static_token("Notion") == "secret_x"
        assert resolve_static_token("NOTION") == "secret_x"


class TestKirakMCPToolsetInit:
    def test_constructs_with_url_and_static_token(self):
        from kirak.ai.mcp_toolsets import KirakMCPToolset
        ts = KirakMCPToolset("github", "http://example.com/mcp/", static_token="tok")
        assert ts._name == "github"
        assert ts._url == "http://example.com/mcp/"
        assert ts._static_token == "tok"
        assert ts._inner is None

    def test_id_property_returns_name(self):
        from kirak.ai.mcp_toolsets import KirakMCPToolset
        ts = KirakMCPToolset("myserver", "http://example.com/", static_token=None)
        assert ts.id == "myserver"

    async def test_for_run_uses_static_token_when_set(self):
        from kirak.ai.mcp_toolsets import KirakMCPToolset
        from kirak.ai.deps import KirakDeps

        ts = KirakMCPToolset("svc", "http://example.com/", static_token="static-tok")

        class FakeCtx:
            deps = KirakDeps(current_user={}, kirak=None, bearer_token="caller-tok")

        copy = await ts.for_run(FakeCtx())
        assert copy._resolved_token == "static-tok"

    async def test_for_run_uses_bearer_token_when_no_static(self):
        from kirak.ai.mcp_toolsets import KirakMCPToolset
        from kirak.ai.deps import KirakDeps

        ts = KirakMCPToolset("svc", "http://example.com/", static_token=None)

        class FakeCtx:
            deps = KirakDeps(current_user={}, kirak=None, bearer_token="caller-tok")

        copy = await ts.for_run(FakeCtx())
        assert copy._resolved_token == "caller-tok"

    async def test_for_run_returns_new_instance(self):
        from kirak.ai.mcp_toolsets import KirakMCPToolset
        from kirak.ai.deps import KirakDeps

        ts = KirakMCPToolset("svc", "http://example.com/", static_token="tok")

        class FakeCtx:
            deps = KirakDeps(current_user={}, kirak=None)

        copy = await ts.for_run(FakeCtx())
        assert copy is not ts

    async def test_get_tools_returns_empty_when_not_entered(self):
        from kirak.ai.mcp_toolsets import KirakMCPToolset

        ts = KirakMCPToolset("svc", "http://example.com/", static_token=None)
        result = await ts.get_tools(None)
        assert result == {}

    async def test_call_tool_asserts_when_not_entered(self):
        from kirak.ai.mcp_toolsets import KirakMCPToolset

        ts = KirakMCPToolset("svc", "http://example.com/", static_token=None)
        with pytest.raises(AssertionError, match="outside of a run"):
            await ts.call_tool("some_tool", {}, None, None)

    async def test_aenter_raises_without_fastmcp(self, monkeypatch):
        import builtins
        real_import = builtins.__import__

        def mock_import(name, *args, **kwargs):
            if name == "pydantic_ai.mcp":
                raise ImportError("No module named 'fastmcp'")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", mock_import)
        from kirak.ai.mcp_toolsets import KirakMCPToolset

        ts = KirakMCPToolset("svc", "http://example.com/", static_token=None)
        ts._resolved_token = ""

        with pytest.raises(ImportError, match="kirak\\[ai-mcp\\]"):
            async with ts:
                pass


class TestKirakMCPToolsetInnerId:
    async def test_servers_on_one_host_keep_their_own_ids(self, monkeypatch):
        # pydantic-ai derives an MCPToolset id from the URL's host, so two Kirak servers
        # on one host would share one label. The inner toolset gets the server name instead.
        import pydantic_ai.mcp as mcp_module
        from kirak.ai.mcp_toolsets import KirakMCPToolset

        created = []

        class FakeMCPToolset:
            def __init__(self, url, **kwargs):
                self.kwargs = kwargs
                created.append(self)

            async def __aenter__(self):
                return self

        monkeypatch.setattr(mcp_module, "MCPToolset", FakeMCPToolset)
        for name in ("crm", "billing"):
            await KirakMCPToolset(name, f"http://api.example.com/mcp/{name}/", static_token="t").__aenter__()

        assert [toolset.kwargs.get("id") for toolset in created] == ["crm", "billing"]

    async def test_only_kirak_own_servers_send_their_instructions_to_the_model(self, monkeypatch):
        # pydantic-ai leaves a server's instructions out unless asked. A Kirak-own server's
        # come from the app's mcp/<name>.json; an external server's are text the app does not control.
        import pydantic_ai.mcp as mcp_module
        from kirak.ai.mcp_toolsets import KirakMCPToolset

        created = []

        class FakeMCPToolset:
            def __init__(self, url, **kwargs):
                self.kwargs = kwargs
                created.append(self)

            async def __aenter__(self):
                return self

        monkeypatch.setattr(mcp_module, "MCPToolset", FakeMCPToolset)
        own = await KirakMCPToolset("crm", "http://api.example.com/mcp/crm/", static_token=None).for_run(
            SimpleNamespace(deps=SimpleNamespace(bearer_token="user-token")))
        await own.__aenter__()
        await KirakMCPToolset("github", "https://mcp.example.org/", static_token="").__aenter__()

        assert [toolset.kwargs.get("include_instructions") for toolset in created] == [True, False]

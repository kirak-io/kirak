# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from __future__ import annotations

from contextlib import AsyncExitStack
from functools import partial
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter

from kirak.catalog.specs.mcp import SERVERS_DIR, path_prefix
from kirak.core.base_module import BaseModule
from kirak.core.exceptions import ConfigurationError
from kirak.core.problems import ERROR
from kirak.mcp.definitions import ServerDefinition, load_servers
from kirak.mcp.functions import FunctionTool, ServerTools
from kirak.mcp.server import OAuthAccess, ServersApp, access_refusal, build_app, build_server
from kirak.mcp.tools import RUN_AGENT_OP, build_tools


class MCP(BaseModule):
    """
    MCP module: the MCP servers declared in the project's mcp/ directory, one JSON file each,
    served at /mcp/<name>/ to any MCP client (the developer's own agents, hosted agents,
    coding and UI-building tools).

    Lifecycle, driven by create_kirak_app():
        validate_startup()  read and check every server file (an error stops startup)
        after_mount(app)    mount one Streamable HTTP app per server
        start() / stop()    run and stop the SDK's session managers (a mounted sub-app's
                            own lifespan never runs)
    An app built with Kirak(app=...) directly calls `await kirak.mcp.start()` itself.
    """

    def __init__(self, kirak_instance: Any = None, servers_dir: Optional[Path] = None):
        super().__init__()
        self._kirak_instance = kirak_instance
        self._servers_dir = servers_dir
        self.servers: Dict[str, ServerDefinition] = {}
        self._sdk_servers: Dict[str, Any] = {}
        self._exit_stack: Optional[AsyncExitStack] = None
        self.function_tools: Dict[str, Dict[str, FunctionTool]] = {}

    def __call__(self, server: str) -> ServerTools:
        """kirak.mcp("support").tool -- register a Python tool on that server, before startup
        (e.g. in on_kirak_ready)."""
        return ServerTools(self.function_tools, server)

    def _setup_module(self):
        self.model_name = "mcp"
        self.slug = "mcp"
        self.operations = {}

    def _root(self) -> Path:
        return Path.cwd()

    @property
    def mount_path(self) -> str:
        routes = getattr(getattr(self._kirak_instance, "manifest", None), "routes", None)
        return path_prefix(getattr(routes, "module_prefixes", None) or {})

    def _enabled_modules(self) -> List[str]:
        kirak = self._kirak_instance
        enabled = getattr(kirak, "enabled_modules", None)
        if enabled is None:
            enabled = getattr(getattr(kirak, "manifest", None), "modules", None) or []
        return list(enabled)

    def validate_startup(self) -> None:
        root = self._root()
        servers_dir = self._servers_dir or root / SERVERS_DIR
        models = getattr(self._kirak_instance, "models", None) or {}
        registered = {server: list(tools) for server, tools in self.function_tools.items()}
        servers, problems = load_servers(servers_dir, root, models, self._enabled_modules(), registered)
        errors = [p for p in problems if p.severity == ERROR]
        if errors:
            details = "\n".join(f"  {p.file}{' at ' + p.path if p.path else ''}: {p.message}" for p in errors)
            raise ConfigurationError(f"Invalid MCP server files:\n{details}", config_key=SERVERS_DIR)
        self.servers = {server.name: server for server in servers}
        if not self.servers:
            self.logger.warning("The mcp module is enabled but %s/ has no server files", servers_dir)
        if self._oauth_settings() is not None:
            self._check_oauth()

    def _oauth_settings(self) -> Any:
        """kirak.json mcp.oauth when it is switched on, else None."""
        manifest = getattr(self._kirak_instance, "manifest", None)
        settings = getattr(getattr(manifest, "mcp", None), "oauth", None)
        return settings if getattr(settings, "enabled", False) is True else None

    def _check_oauth(self) -> None:
        if not self._kirak_instance.manifest.base_url:
            raise ConfigurationError("mcp.oauth is enabled, but base_url is not set in kirak.json: it is the address "
                                     "OAuth clients sign in at. Set it to the app's public URL.", config_key="base_url")
        if not self._kirak_instance.auth.config.verification_key:
            raise ConfigurationError("mcp.oauth is enabled, but KIRAK_AUTH_VERIFICATION_KEY is not set: it encrypts "
                                     "the sign-in codes.", config_key="KIRAK_AUTH_VERIFICATION_KEY")

    def router(self) -> APIRouter:
        """No FastAPI routes: each server is a mounted ASGI app (after_mount)."""
        return APIRouter()

    def _agents(self) -> Dict[str, Any]:
        """The definitions of the agents ai.run_agent tools fix, by name (none without the ai
        module). An unknown agent is left out: its tool keeps the generic schema, and the run
        answers AGENT_NOT_FOUND."""
        if "ai" not in self._enabled_modules():
            return {}
        names = {
            (tool.fixed or {}).get("agent")
            for definition in self.servers.values() for tool in definition.tools
            if tool.operation == RUN_AGENT_OP
        }
        agents = {}
        for name in sorted(n for n in names if isinstance(n, str)):
            defn = self._kirak_instance.ai.agent_definitions().get(name)
            if defn is not None:
                agents[name] = defn
            else:
                self.logger.warning("An MCP tool runs agent '%s', which has no file in agents/", name)
        return agents

    def _mount_oauth(self, app: Any) -> Dict[str, OAuthAccess]:
        """Serve the OAuth endpoints; what each server needs to accept their tokens, by name."""
        settings = self._oauth_settings()
        if settings is None:
            return {}
        from kirak.auth.oauth_server.protocol import Resource
        from kirak.auth.oauth_server.routes import build_router
        from kirak.auth.oauth_server.server import SIGN_IN_PATH, OAuthServer

        auth = self._kirak_instance.auth
        issuer = self._kirak_instance.manifest.base_url
        oauth = OAuthServer(auth, settings, issuer, [
            Resource(name=name, description=definition.description, url=f"{issuer}{self.mount_path}/{name}/",
                     refusal=partial(access_refusal, definition))
            for name, definition in self.servers.items()
        ])
        if not settings.login_page_url:
            auth.own_redirect_urls.append(issuer + SIGN_IN_PATH)
        app.include_router(build_router(oauth))
        self.logger.info("MCP sign-in with OAuth at %s/oauth/authorize", issuer)
        return {
            name: OAuthAccess(tokens=oauth.token_reader(resource), metadata_url=oauth.resource_metadata_url(resource),
                              scope=resource.scope)
            for name, resource in oauth.resources.items()
        }

    def after_mount(self, app: Any) -> None:
        oauth = self._mount_oauth(app)
        models = getattr(self._kirak_instance, "models", None) or {}
        agents = self._agents()
        apps = {}
        for name, definition in self.servers.items():
            functions = list(self.function_tools.get(name, {}).values())
            tools = build_tools(list(definition.tools), functions, models, agents)
            server = build_server(definition, tools, self._kirak_instance)
            self._sdk_servers[name] = server
            apps[name] = build_app(definition, server, self._kirak_instance, oauth.get(name))
            self.logger.info("MCP server '%s' at %s/%s/ (%d tools)", name, self.mount_path, name, len(tools))
        app.mount(self.mount_path, ServersApp(apps))

    async def start(self) -> None:
        """Run the servers' session managers. Once per app: the SDK runs each manager once."""
        if self._exit_stack is not None:
            return
        stack = AsyncExitStack()
        await stack.__aenter__()
        try:
            for server in self._sdk_servers.values():
                await stack.enter_async_context(server.session_manager.run())
        except BaseException:
            await stack.__aexit__(None, None, None)
            raise
        self._exit_stack = stack

    async def stop(self) -> None:
        if self._exit_stack is None:
            return
        stack, self._exit_stack = self._exit_stack, None
        await stack.__aexit__(None, None, None)

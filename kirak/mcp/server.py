# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
One MCP server: the SDK's low-level server with Kirak's tool list and tool calls, behind an
ASGI layer that settles who is calling before the SDK sees the request.

    POST /mcp/<name>/
      0. Host: mcp.allowed_hosts, else base_url's host                       -> 400
         Origin, sent by browsers only: base_url's or kirak.json cors        -> 403
      1. credential: Authorization: Bearer <JWT, API key or, with mcp.oauth,
         an OAuth access token for this server>                              -> 401
      2. the server's access level (kirak.core.access_levels), then its roles -> 401 / 403
      3. rate limit, per caller (per client IP for a guest)                  -> 429
      4. the SDK: tools/list, tools/call (as the caller)

Stateless Streamable HTTP: a request carries everything it needs, so several workers need
no sticky routing.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.transport_security import TransportSecuritySettings
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import get_route_path

from kirak.auth.operations.get_current_user import OAUTH_TOKENS_STATE_KEY
from kirak.auth.utils.api_key_scopes import MCP_SERVER_STATE_KEY
from kirak.middleware.origin import _origin_allowed
from kirak.core import access_levels
from kirak.core.exceptions import AuthenticationError, KirakException
from kirak.mcp.definitions import ServerDefinition
from kirak.mcp import agent_approval, confirmation
from kirak.mcp.tools import (
    CONFIRMATION_DECLINED, CONFIRMATION_UNAVAILABLE, CONFIRMATION_USED, INVALID_ARGUMENTS, UNKNOWN_TOOL, ServerTool,
    argument_errors, call_tool, error_result,
)

CALLER_STATE_KEY = "kirak_caller"
CLIENT_IP_STATE_KEY = "kirak_client_ip"
RATE_LIMIT_WINDOW_SECONDS = 60
MONITORING_MODULE = "monitoring"
MISSING_TOKEN = "MISSING_TOKEN"

logger = logging.getLogger("mcp")


async def _confirmation_gate(kirak: Any, ctx: Any, params: types.CallToolRequestParams, tool: ServerTool,
                             arguments: Dict[str, Any], caller: Dict[str, Any], secret: str) -> Tuple[Optional[Any], str]:
    """(None, outcome) when the tool may run; else (what to answer instead, outcome): the
    confirmation form, or an error (invalid arguments are refused before anyone is asked)."""
    name = params.name
    if not tool.requires_confirmation:
        return None, confirmation.NOT_NEEDED
    if not confirmation.can_ask(getattr(ctx, "protocol_version", None)):
        return error_result(CONFIRMATION_UNAVAILABLE,
                            f"'{name}' needs a person's confirmation, which needs an MCP client on protocol "
                            f"{confirmation.MULTI_ROUND_TRIP_PROTOCOL} or newer"), confirmation.UNAVAILABLE
    problems = argument_errors(tool, arguments)
    if problems:
        return error_result(INVALID_ARGUMENTS, "; ".join(problems)), confirmation.NOT_ASKED
    decided = confirmation.decision(params, name, arguments, caller, secret)
    if decided is None:
        form = confirmation.ask(name, tool.definition.description or "", arguments, caller, secret)
        return form, confirmation.ASKED
    if not decided:
        return error_result(CONFIRMATION_DECLINED, f"The person did not approve '{name}'"), confirmation.DECLINED
    try:
        first_use = await confirmation.claim(kirak, params.request_state)
    except KirakException:
        return error_result(CONFIRMATION_UNAVAILABLE, "The approval could not be recorded; try again later",
                            503), confirmation.UNAVAILABLE
    if not first_use:
        return error_result(CONFIRMATION_USED, f"The approval for '{name}' was already used"), confirmation.USED
    return None, confirmation.ACCEPTED


def _record(kirak: Any, server: str, name: str, tool: Optional[ServerTool], caller: Any,
            result: Any, outcome: str, started: float) -> None:
    """One mcp_calls row in the monitoring store, when the monitoring module is on. Never
    fails the call."""
    enabled = getattr(kirak, "enabled_modules", None)
    if enabled is None:
        enabled = getattr(getattr(kirak, "manifest", None), "modules", None) or []
    if MONITORING_MODULE not in enabled:
        return
    if isinstance(result, types.InputRequiredResult):
        status, error_code = "asked", None
    elif getattr(result, "is_error", False):
        status, error_code = "error", (result.structured_content or {}).get("error")
    else:
        status, error_code = "ok", None
    user_id = (caller or {}).get("user_id") or (caller or {}).get("id")
    try:
        kirak.monitoring.enqueue_mcp_call({
            "server": server,
            "tool": name,
            "kind": None if tool is None else ("operation" if tool.ref else "function"),
            "ref": tool.ref if tool is not None else None,
            "user_id": None if user_id is None else str(user_id),
            "status": status,
            "error_code": error_code,
            "confirmation": outcome,
            "duration_ms": (time.monotonic() - started) * 1000,
            "client_id": (caller or {}).get("oauth_client_id"),
        })
    except Exception:
        logger.exception("Recording MCP call '%s' on server '%s' failed", name, server)


def build_server(definition: ServerDefinition, tools: Dict[str, ServerTool], kirak: Any) -> Server:
    async def on_list_tools(ctx: Any, params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=[tool.definition for tool in tools.values()])

    async def answer(ctx: Any, params: types.CallToolRequestParams, tool: Optional[ServerTool],
                     caller: Any, client_ip: Optional[str]) -> Tuple[Any, str]:
        if tool is None:
            return error_result(UNKNOWN_TOOL, f"No tool '{params.name}' on this server"), confirmation.NOT_NEEDED
        if caller is None:  # the ASGI layer always sets it; never run a tool without a caller
            return error_result("MISSING_TOKEN", "No caller for this request"), confirmation.NOT_NEEDED
        arguments = params.arguments or {}
        secret = kirak.auth.config.jwt_secret_key
        if agent_approval.is_agent_tool(tool):
            # An answer to an approval form of the agent behind the tool: continue that run.
            approval = agent_approval.answered(params, params.name, arguments, caller, secret)
            if approval is not None:
                result = await agent_approval.continue_run(kirak, ctx, tool, params.name, arguments, caller,
                                                           secret, *approval)
                return result, confirmation.ACCEPTED if approval[1].endswith(agent_approval.ACCEPTED) else confirmation.DECLINED
        refused, outcome = await _confirmation_gate(kirak, ctx, params, tool, arguments, caller, secret)
        if refused is not None:
            return refused, outcome
        result = await call_tool(kirak, tool, arguments, caller, client_ip)
        if agent_approval.is_agent_tool(tool):
            result = await agent_approval.ask_or_return(kirak, ctx, tool, params.name, arguments, caller, secret, result)
        return result, outcome

    async def on_call_tool(ctx: Any, params: types.CallToolRequestParams) -> Any:
        started = time.monotonic()
        tool = tools.get(params.name)
        state = getattr(getattr(ctx, "request", None), "state", None)
        caller = getattr(state, CALLER_STATE_KEY, None)
        result, outcome = await answer(ctx, params, tool, caller, getattr(state, CLIENT_IP_STATE_KEY, None))
        _record(kirak, definition.name, params.name, tool, caller, result, outcome, started)
        return result

    return Server(
        definition.name,
        description=definition.description,
        instructions=definition.instructions,
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )


def _error(status: int, code: str, message: str, headers: Optional[Dict[str, str]] = None) -> JSONResponse:
    body = {"statusCode": status, "status": "error", "error": code, "message": message, "data": None}
    return JSONResponse(body, status_code=status, headers=headers)


@dataclass(frozen=True)
class OAuthAccess:
    """What one server needs to accept OAuth sign-ins (kirak.auth.oauth_server)."""

    tokens: Any          # reads the access tokens issued for it
    metadata_url: str    # its protected resource metadata, where a client learns how to sign in
    scope: str


def _unauthorized(code: str, message: str, oauth: Optional[OAuthAccess] = None) -> JSONResponse:
    challenge = "Bearer"
    if oauth is not None:
        challenge += f' resource_metadata="{oauth.metadata_url}", scope="{oauth.scope}"'
        if code != MISSING_TOKEN:
            challenge += ', error="invalid_token"'
    return _error(401, code, message, {"WWW-Authenticate": challenge})


def access_refusal(definition: ServerDefinition, caller: Dict[str, Any]) -> Optional[str]:
    """Why this caller may not use the server, or None; access_levels.AUTHENTICATION_REQUIRED for
    a guest."""
    denial = access_levels.access_denial(definition.access, caller)
    if denial:
        return denial
    if definition.roles and access_levels.caller_role(caller) not in definition.roles:
        return f"MCP server '{definition.name}' is for roles: {', '.join(definition.roles)}"
    return None


async def _resolve_caller(kirak: Any, request: Request) -> Dict[str, Any]:
    """The caller (kirak.auth resolve_caller), guest without a credential. Raises
    AuthenticationError for a credential that is present but invalid."""
    from kirak.auth.operations.get_current_user import resolve_caller
    return await resolve_caller(kirak.auth, request)


def _client_ip(kirak: Any, request: Request) -> str:
    from kirak.core.utils.crud_rate_limit import app_client_ip

    return app_client_ip(request, kirak)


def _rate_limit_key(definition: ServerDefinition, caller: Dict[str, Any], request: Request, kirak: Any) -> str:
    user_id = caller.get("user_id") or caller.get("id")
    if user_id is not None and caller.get("role") != access_levels.GUEST_ROLE:
        return f"mcp:{definition.name}:user:{user_id}"
    return f"mcp:{definition.name}:ip:{_client_ip(kirak, request)}"


def _rate_limit_enabled(kirak: Any) -> bool:
    settings = getattr(getattr(kirak, "manifest", None), "rate_limit", None)
    return bool(getattr(settings, "enabled", True))


async def admit(definition: ServerDefinition, kirak: Any, request: Request,
                oauth: Optional[OAuthAccess] = None) -> Tuple[Optional[Dict[str, Any]], Optional[JSONResponse]]:
    """(caller, None) when the request may reach the server, else (None, the error response)."""
    origin = request.headers.get("origin")
    if not _origin_allowed(getattr(kirak, "manifest", None), origin):
        return None, _error(403, "PERMISSION_DENIED", f"Origin '{origin}' may not call MCP servers; "
                            "list it in kirak.json cors.origins")
    try:
        caller = await _resolve_caller(kirak, request)
    except AuthenticationError as e:
        return None, _unauthorized(e.code or "INVALID_TOKEN", e.message, oauth)
    except KirakException as e:
        return None, _error(e.status_code or 401, e.code or "AUTHENTICATION_FAILED", e.message)

    denial = access_refusal(definition, caller)
    if denial == access_levels.AUTHENTICATION_REQUIRED:
        return None, _unauthorized(MISSING_TOKEN, f"MCP server '{definition.name}' needs a signed-in caller", oauth)
    if denial:
        return None, _error(403, "PERMISSION_DENIED", denial)
    if caller.get("is_active", True) is False:
        return None, _error(403, "ACCOUNT_INACTIVE", "The account is deactivated")

    if _rate_limit_enabled(kirak):
        from kirak.core.utils.crud_rate_limit import enforce_rate_limit

        limited, _ = await enforce_rate_limit(
            _rate_limit_key(definition, caller, request, kirak), definition.rate_limit_per_minute,
            RATE_LIMIT_WINDOW_SECONDS, db=getattr(kirak, "db", None),
        )
        if limited is not None:
            return None, limited
    return caller, None


class ServersApp:
    """The ASGI app mounted at /mcp: /mcp/<name> and /mcp/<name>/ both reach that server
    (no redirect: not every MCP client follows one on POST); anything else is a 404."""

    def __init__(self, apps: Dict[str, Any]):
        self.apps = apps

    async def __call__(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        name, _, rest = get_route_path(scope).lstrip("/").partition("/")
        app = self.apps.get(name)
        if app is None or rest:
            await _error(404, "NOT_FOUND", "No MCP server at this path")(scope, receive, send)
            return
        root_path = scope.get("root_path", "") + f"/{name}"
        await app({**scope, "root_path": root_path, "path": root_path + "/"}, receive, send)


def _allowed_hosts(manifest: Any) -> List[str]:
    """The Host names the endpoints accept: mcp.allowed_hosts, else base_url's host. Empty when
    neither is set, and then the Host is not checked."""
    configured = list(getattr(getattr(manifest, "mcp", None), "allowed_hosts", None) or [])
    if configured:
        return configured
    host = urlsplit(getattr(manifest, "base_url", "") or "").hostname
    return [host] if host else []


def build_app(definition: ServerDefinition, server: Server, kirak: Any,
              oauth: Optional[OAuthAccess] = None) -> Any:
    """One server's ASGI app, served at its root path: the Host check, then admit(), then the
    SDK's Streamable HTTP app."""
    sdk_app = server.streamable_http_app(
        streamable_http_path="/",
        stateless_http=True,
        json_response=True,
        # The SDK's DNS rebinding protection accepts localhost Host headers only, which
        # refuses every real hostname; the Host check is TrustedHostMiddleware below, and
        # admit() checks Origin.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    async def app(scope: Dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await sdk_app(scope, receive, send)
            return
        # Before the caller is resolved: an API key with scopes is accepted only where they
        # name this server (kirak/auth/utils/api_key_scopes.py).
        scope.setdefault("state", {})[MCP_SERVER_STATE_KEY] = definition.name
        if oauth is not None:
            scope["state"][OAUTH_TOKENS_STATE_KEY] = oauth.tokens
        request = Request(scope, receive)
        caller, refused = await admit(definition, kirak, request, oauth)
        if refused is not None:
            await refused(scope, receive, send)
            return
        state = scope["state"]
        state[CALLER_STATE_KEY] = caller
        # Model rate_limit blocks key tool calls by IP, as REST does (run_operation).
        state[CLIENT_IP_STATE_KEY] = _client_ip(kirak, request)
        await sdk_app(scope, receive, send)

    hosts = _allowed_hosts(getattr(kirak, "manifest", None))
    if not hosts:
        return app
    return TrustedHostMiddleware(app, allowed_hosts=hosts)

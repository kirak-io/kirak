# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
The OAuth endpoints, at the app's root. They speak the OAuth wire format, not Kirak's
envelope, except the two the sign-in page calls (/oauth/authorize/request and /decision).
"""
from __future__ import annotations

import json
import secrets
from pathlib import Path
from typing import Any, Callable, Dict, Optional
from urllib.parse import parse_qsl, urlsplit

from fastapi import APIRouter, Body, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from kirak.auth.operations.get_current_user import resolve_caller
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import AuthenticationError, KirakException
from kirak.core.route_operation import route_answer
from kirak.core.utils.crud_rate_limit import app_client_ip, enforce_rate_limit

from . import clients
from .protocol import (
    ACCESS_DENIED, INVALID_CLIENT_METADATA, INVALID_REQUEST, TEMPORARILY_UNAVAILABLE, OAuthError, Resource,
)
from .server import SIGN_IN_PATH, OAuthServer, RedirectError

_FORM = "application/x-www-form-urlencoded"
_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
_METADATA_HEADERS = {"Cache-Control": "public, max-age=300"}
_RATE_WINDOW_SECONDS = 60
# Requests per minute and IP. A hosted client calls register, token and revoke from its own few
# addresses for all its users.
_RATE_LIMITS = {"register": 30, "authorize": 30, "token": 300, "revoke": 300, "page": 60}

_templates = Jinja2Templates(directory=str(Path(__file__).parent.parent / "templates"))

_REQUEST_ANSWER = route_answer({
    "type": "object",
    "required": ["client", "redirect_host", "redirect_is_local", "server", "scope"],
    "properties": {
        "client": {"type": "object", "properties": {
            "name": {"type": "string", "description": "The name the client gave itself."},
            "uri": {"type": ["string", "null"]},
            "verified_host": {"type": ["string", "null"],
                              "description": "The host that vouches for the client; null when nothing does."},
        }},
        "redirect_host": {"type": "string", "description": "Where the user is sent after answering. Show it."},
        "redirect_is_local": {"type": "boolean", "description": "It is a program on the user's own computer."},
        "server": {"type": "object", "properties": {
            "name": {"type": "string"}, "description": {"type": "string"}}},
        "scope": {"type": "string", "examples": ["mcp:support"]},
    },
})
_DECISION_ANSWER = route_answer({
    "type": "object", "required": ["redirect"],
    "properties": {"redirect": {"type": "string", "description": "Send the browser here."}},
})


def _oauth_error(exc: OAuthError) -> JSONResponse:
    return JSONResponse({"error": exc.code, "error_description": exc.description},
                        status_code=exc.status_code, headers=_NO_STORE)


def _page_error(exc: OAuthError) -> KirakException:
    """An OAuth error in Kirak's envelope, for the sign-in page."""
    status = 403 if exc.code == ACCESS_DENIED else 400
    return KirakException(exc.description, code=exc.code.upper(), status_code=status)


async def _form(request: Request) -> Dict[str, str]:
    """A form body, read with the standard library so a plain install (no python-multipart) works."""
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != _FORM:
        raise OAuthError(INVALID_REQUEST, f"The body must be {_FORM}")
    fields = parse_qsl((await request.body()).decode("utf-8", errors="replace"), keep_blank_values=True)
    form = dict(fields)
    if len(form) != len(fields):
        raise OAuthError(INVALID_REQUEST, "A parameter was sent more than once")
    return form


async def _answer_oauth(run: Callable[[], Any]) -> Any:
    """run()'s answer, or its failure in the OAuth wire format."""
    try:
        return await run()
    except OAuthError as exc:
        return _oauth_error(exc)
    except KirakException as exc:
        if exc.status_code < 500:
            raise
        return _oauth_error(OAuthError(TEMPORARILY_UNAVAILABLE, "Please try again later", 503))


def _page_headers(nonce: str) -> Dict[str, str]:
    """No other site may frame the page, so its Approve button cannot be clicked through one, and
    only its own script and style run."""
    return {
        **_NO_STORE,
        "Referrer-Policy": "no-referrer",
        "X-Frame-Options": "DENY",
        "Content-Security-Policy": (
            f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; img-src 'self' https: data:; "
            "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        ),
    }


def build_router(server: OAuthServer) -> APIRouter:
    router = APIRouter()
    auth = server.auth
    manifest = auth.kirak.manifest

    async def limited(request: Request, name: str) -> Optional[JSONResponse]:
        if not getattr(manifest.rate_limit, "enabled", True):
            return None
        key = f"oauth:{name}:ip:{app_client_ip(request, auth.kirak)}"
        refused, _ = await enforce_rate_limit(key, _RATE_LIMITS[name], _RATE_WINDOW_SECONDS, db=auth.kirak.db,
                                              logger=auth.logger, fail_closed=True)
        return refused

    def page(request: Request, status_code: int = 200, **context: Any) -> Response:
        nonce = secrets.token_urlsafe(16)
        branding = manifest.branding
        return _templates.TemplateResponse(request, "oauth_sign_in.html", {
            "nonce": nonce,
            "logo": branding.logo,
            "website_url": branding.website_url if auth.config.registration == "open" else "",
            "auth_path": auth.mount_path,
            "page_url": server.issuer + SIGN_IN_PATH,
            "cookie_session": bool(auth.config.cookie_name),
            "providers": sorted(auth._enabled_providers),
            "error": "",
            **context,
        }, status_code=status_code, headers=_page_headers(nonce))

    # ---- metadata ----

    def add_metadata(url: str, document: Callable[[], Dict[str, Any]]) -> None:
        async def serve() -> JSONResponse:
            return JSONResponse(document(), headers=_METADATA_HEADERS)
        path = urlsplit(url).path
        # Clients write the URL with and without the trailing slash.
        for variant in dict.fromkeys((path, path.rstrip("/"))):
            router.add_api_route(variant, serve, methods=["GET"], include_in_schema=False)

    def add_resource(resource: Resource) -> None:
        add_metadata(server.resource_metadata_url(resource), lambda: server.resource_metadata(resource))

    for resource in server.resources.values():
        add_resource(resource)
    issuer_path = urlsplit(server.issuer).path
    add_metadata(f"/.well-known/oauth-authorization-server{issuer_path}", server.metadata)

    # ---- the client's requests ----

    @router.post("/oauth/register", include_in_schema=False)
    async def register(request: Request) -> Any:
        async def run() -> Any:
            refused = await limited(request, "register")
            if refused:
                return refused
            if not server.clients.open_registration:
                raise OAuthError(ACCESS_DENIED, "Clients cannot register themselves here; ask the app's owner", 403)
            try:
                metadata = json.loads(await request.body())
            except ValueError:
                raise OAuthError(INVALID_CLIENT_METADATA, "The body must be a JSON object") from None
            return JSONResponse(await clients.register(auth.kirak, metadata), status_code=201, headers=_NO_STORE)
        return await _answer_oauth(run)

    @router.get("/oauth/authorize", include_in_schema=False)
    async def authorize(request: Request) -> Any:
        refused = await limited(request, "authorize")
        if refused:
            return refused
        try:
            if len(dict(request.query_params)) != len(request.query_params.multi_items()):
                raise OAuthError(INVALID_REQUEST, "A parameter was sent more than once")
            url = await server.authorize(request.query_params)
        except RedirectError as exc:
            url = exc.url
        except OAuthError as exc:
            return page(request, status_code=exc.status_code, error=exc.description)
        return RedirectResponse(url, status_code=302, headers=_NO_STORE)

    @router.post("/oauth/token", include_in_schema=False)
    async def token(request: Request) -> Any:
        async def run() -> Any:
            refused = await limited(request, "token")
            return refused or JSONResponse(await server.token(await _form(request)), headers=_NO_STORE)
        return await _answer_oauth(run)

    @router.post("/oauth/revoke", include_in_schema=False)
    async def revoke(request: Request) -> Any:
        async def run() -> Any:
            refused = await limited(request, "revoke")
            if refused:
                return refused
            await server.revoke(await _form(request))
            return Response(status_code=200, headers=_NO_STORE)
        return await _answer_oauth(run)

    # ---- the sign-in page ----

    if not server.settings.login_page_url:
        @router.get(SIGN_IN_PATH, include_in_schema=False)
        async def sign_in(request: Request) -> Any:
            return page(request)

    @router.get("/oauth/authorize/request", openapi_extra=_REQUEST_ANSWER, tags=["mcp: sign-in"],
                summary="For the app's own sign-in page: which client asks for what, from its oauth_request")
    async def authorize_request(request: Request, oauth_request: str = Query(...)) -> Any:
        refused = await limited(request, "page")
        if refused:
            return refused
        try:
            data = server.describe_request(oauth_request)
        except OAuthError as exc:
            raise _page_error(exc) from exc
        return JSONResponse(create_success_response(data=data, message="Sign-in request"), headers=_NO_STORE)

    @router.post("/oauth/authorize/decision", openapi_extra=_DECISION_ANSWER, tags=["mcp: sign-in"],
                 summary=("For the app's own sign-in page: the signed-in user's answer, `oauth_request` and "
                          "`approve` -> `data.redirect`, where to send the browser. Access token only, not an API key"))
    async def authorize_decision(request: Request, payload: dict = Body(...)) -> Any:
        refused = await limited(request, "page")
        if refused:
            return refused
        caller = await resolve_caller(auth, request)
        if not caller.get("user_id"):
            raise AuthenticationError("Authentication required", code="MISSING_TOKEN")
        if not caller.get("token"):
            raise AuthenticationError("Connecting an app needs an access token, not an API key", code="INVALID_TOKEN")
        approve = payload.get("approve")
        if not isinstance(approve, bool):
            raise KirakException("approve must be true or false", code="VALIDATION_ERROR", status_code=400)
        try:
            url = await server.decide(payload.get("oauth_request"), approve, caller["user_id"])
        except OAuthError as exc:
            raise _page_error(exc) from exc
        return JSONResponse(create_success_response(data={"redirect": url}, message="Answer recorded"),
                            headers=_NO_STORE)

    return router

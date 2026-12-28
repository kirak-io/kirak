# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""HTTP routes of the integrations module, mounted at /integrations. Each route hands its payload to an
operation through dispatch. The browser's GET connect and the provider's callback answer with a redirect,
and the callback answers a request from the provider, so they take no bearer token: the signed ticket and
state, and the browser cookie, are what authorize them."""
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Body, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from kirak.core import webhooks as core_webhooks
from kirak.core.exceptions import ConfigurationError, KirakException, ValidationError

from kirak.core.context import set_request_context
from kirak.core.route_operation import route_operation

from . import limits
from .instances import instance, public_base, redirect_uri
from .operations.connect import login_hop
from .operations.webhook import webhook_config
from .operations.calls import target_of
from .state import HOP_COOKIE, STATE_COOKIE, STATE_COOKIE_MAX_AGE

PROXY_METHODS = {"GET": "get", "POST": "post", "PUT": "put", "PATCH": "patch", "DELETE": "delete"}
FORM_CONTENT_TYPE = "application/x-www-form-urlencoded"


def _state_cookie_options(module: Any, name: str) -> dict:
    """Where and how the state cookie is set. The provider may send the callback as a form POST from its own site
    (response_mode=form_post, Apple), and a browser sends a SameSite=Lax cookie on no cross-site POST, so on https
    it is SameSite=None. Plain http keeps Lax: browsers refuse SameSite=None without Secure. The path is the
    callback's, as the browser sees it, so the cookie goes with no other request."""
    secure = public_base(module).startswith("https://")
    return {"path": urlsplit(redirect_uri(module, name)).path, "secure": secure,
            "samesite": "none" if secure else "lax"}


async def _form_fields(request: Request) -> dict:
    """The fields of a urlencoded POST body, read with the standard library so a plain install (no
    python-multipart) works."""
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type != FORM_CONTENT_TYPE:
        raise ValidationError(f"The callback body must be {FORM_CONTENT_TYPE}.")
    body = (await request.body()).decode("utf-8", errors="replace")
    return {key: values[0] for key, values in parse_qs(body, keep_blank_values=True).items()}


def _with_query(url: str, params: dict) -> str:
    """return_to with the result added to its query. The app's own query, if any, is kept."""
    parts = urlsplit(url)
    query = parse_qsl(parts.query) + list(params.items())
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _public_url(module: Any, request: Request) -> str:
    """The URL the service called, for a signature over it (Square, Twilio): base_url's scheme and host with the
    request's path and query. Behind a proxy or tunnel the request arrives at another address, which the service
    did not sign. Without base_url, the URL as received."""
    try:
        base = urlsplit(public_base(module))
    except ConfigurationError:
        return str(request.url)
    path = request.url.path
    if base.path and not path.startswith(base.path):
        path = base.path.rstrip("/") + path
    return urlunsplit((base.scheme, base.netloc, path, request.url.query, ""))


def _client_ip(request: Request) -> str:
    from kirak.core.utils.crud_rate_limit import request_client_ip
    return request_client_ip(request)


# The {name} path parameter fills every operation's integration param.
_NAME_FILLS = {"name": "integration"}


def get_router(module):
    router = APIRouter()  # the prefix comes from kirak_instance.py mount_routers()

    @router.get("", openapi_extra=route_operation("integrations.list_integrations"))
    async def list_integrations(request: Request):
        set_request_context(request)
        return JSONResponse(await module.list_integrations({}))

    @router.get("/connections", openapi_extra=route_operation("integrations.list_connections"))
    async def list_connections(request: Request):
        set_request_context(request)
        return JSONResponse(await module.list_connections({}))

    @router.post("/{name}/connect", openapi_extra=route_operation("integrations.start_connect", path=_NAME_FILLS))
    async def start_connect(name: str, request: Request, payload: dict = Body(...)):
        set_request_context(request)
        return JSONResponse(await module.start_connect({"integration": name, **payload}))

    @router.get("/{name}/connect", openapi_extra=route_operation("integrations.open_connect", path=_NAME_FILLS),
                response_class=RedirectResponse, status_code=302)
    async def open_connect(name: str, request: Request, ticket: str = ""):
        limited = await limits.exceeded(module, f"connect:ip:{_client_ip(request)}", limits.CONNECT_PER_IP)
        if limited is not None:
            return limited
        set_request_context(request)
        result = (await module.open_connect({"integration": name, "ticket": ticket}))["data"]
        response = RedirectResponse(result["authorize_url"], status_code=302)
        response.set_cookie(STATE_COOKIE, result["state_cookie"], max_age=STATE_COOKIE_MAX_AGE, httponly=True,
                            **_state_cookie_options(module, name))
        if result.get("hop_cookie"):
            # Under the callback's path, so the log-in hop at <callback>/login gets it too.
            response.set_cookie(HOP_COOKIE, result["hop_cookie"], max_age=STATE_COOKIE_MAX_AGE, httponly=True,
                                **_state_cookie_options(module, name))
        return response

    async def finish_connect(name: str, request: Request):
        """The provider's callback: a GET with the result in the query, or a form POST (response_mode=form_post),
        whose fields are read instead of the query."""
        limited = await limits.exceeded(module, f"callback:ip:{_client_ip(request)}", limits.CONNECT_PER_IP)
        if limited is not None:
            return limited
        set_request_context(request)
        query = await _form_fields(request) if request.method == "POST" else dict(request.query_params)
        result = (await module.finish_connect({
            "integration": name,
            "state": query.get("state"),
            "code": query.get("code"),
            "error": query.get("error"),
            "cookie": request.cookies.get(STATE_COOKIE),
            "callback": query,
        }))["data"]
        if result["error"] is None:
            params = {"integration": name, "status": "connected"}
        else:
            params = {"integration": name, "error": result["error"]}
        # After a form POST, 303 makes the browser follow with a GET.
        status = 303 if request.method == "POST" else 302
        response = RedirectResponse(_with_query(result["return_to"], params), status_code=status)
        options = _state_cookie_options(module, name)
        for cookie in (STATE_COOKIE, HOP_COOKIE):
            response.delete_cookie(cookie, path=options["path"], secure=options["secure"],
                                   samesite=options["samesite"], httponly=True)
        return response

    # One route per method: a route with methods=["GET", "POST"] gives both the same OpenAPI operation id.
    for method in ("GET", "POST"):
        router.add_api_route("/{name}/callback", finish_connect, methods=[method],
                             openapi_extra=route_operation("integrations.finish_connect", path=_NAME_FILLS),
                             response_class=RedirectResponse, status_code=303 if method == "POST" else 302)

    @router.get("/{name}/callback/login",
                openapi_extra=route_operation("integrations.finish_connect", path=_NAME_FILLS),
                response_class=RedirectResponse, status_code=302)
    async def connect_login_hop(name: str, request: Request):
        """The app's log-in URL, for a service that sends the browser there between consent and the callback
        (Amazon SP-API, auth.login_hop): back to the service with the state."""
        limited = await limits.exceeded(module, f"callback:ip:{_client_ip(request)}", limits.CONNECT_PER_IP)
        if limited is not None:
            return limited
        set_request_context(request)
        target, params = login_hop(module, name, dict(request.query_params), request.cookies.get(STATE_COOKIE),
                                   request.cookies.get(HOP_COOKIE))
        # The service asks that its URLs not leak in a Referer (Amazon: Referrer-Policy: no-referrer).
        return RedirectResponse(_with_query(target, params), status_code=302,
                                headers={"Referrer-Policy": "no-referrer"})

    @router.delete("/{name}/connections/{connection_id}",
                   openapi_extra=route_operation("integrations.disconnect", path=_NAME_FILLS))
    async def disconnect(name: str, connection_id: str, request: Request):
        set_request_context(request)
        return JSONResponse(await module.disconnect({"integration": name, "connection_id": connection_id}))

    def proxy_route(http_method: str, operation: str) -> None:
        async def proxy(name: str, request: Request):
            set_request_context(request)
            path, query = target_of(request.query_params.get("path") or "")
            raw = await request.body()
            body = await request.json() if raw and http_method in ("POST", "PUT", "PATCH") else None
            return JSONResponse(await module.proxy(operation, {"integration": name, "path": path,
                                                               "query": query, "body": body}))

        proxy.__name__ = f"proxy_{operation}"
        router.add_api_route(f"/{{name}}/proxy", proxy, methods=[http_method],
                             openapi_extra=route_operation(f"integrations.{operation}", path=_NAME_FILLS))

    for http_method, operation in PROXY_METHODS.items():
        proxy_route(http_method, operation)

    @router.put("/{name}/key", openapi_extra=route_operation("integrations.save_key", path=_NAME_FILLS))
    async def save_key(name: str, request: Request, payload: dict = Body(...)):
        set_request_context(request)
        return JSONResponse(await module.save_key({"integration": name, **payload}))

    @router.get("/{name}/webhooks", openapi_extra=route_operation("integrations.handle_webhook", path=_NAME_FILLS))
    async def webhook_handshake(name: str, request: Request):
        """A service that checks the URL with a GET and a query parameter or header to echo (Dropbox's challenge,
        Meta's hub.challenge). Only a query or header handshake the profile declares is answered; deliveries are
        POSTs."""
        limited = await limits.exceeded(module, f"webhook:ip:{_client_ip(request)}:{name}", limits.WEBHOOK_PER_IP)
        if limited is not None:
            return limited
        handshake = webhook_config(instance(module, name)).get("handshake") or {}
        answer = None
        if handshake.get("kind") in ("query", core_webhooks.HANDSHAKE_HEADER):
            answer = core_webhooks.answer_handshake(handshake, query=dict(request.query_params), body=b"",
                                                    headers=dict(request.headers))
        if answer is None:
            return Response(status_code=405, headers={"Allow": "POST"})
        return Response(answer.body, media_type=answer.media_type, headers={"X-Content-Type-Options": "nosniff"})

    @router.post("/{name}/webhooks", openapi_extra=route_operation("integrations.handle_webhook", path=_NAME_FILLS))
    async def webhook(name: str, request: Request):
        limited = await limits.exceeded(module, f"webhook:ip:{_client_ip(request)}:{name}", limits.WEBHOOK_PER_IP)
        if limited is not None:
            return limited
        provider = instance(module, name)
        config = webhook_config(provider)
        try:
            body = await core_webhooks.read_limited_body(request.stream())
        except core_webhooks.WebhookTooLarge as too_large:
            return JSONResponse({"error": core_webhooks.BODY_TOO_LARGE, "details": too_large.details},
                                status_code=413)
        handshake = config.get("handshake")
        if handshake:
            answer = core_webhooks.answer_handshake(handshake, query=dict(request.query_params), body=body,
                                                    headers=dict(request.headers))
            if answer is not None:
                return Response(answer.body, media_type=answer.media_type)
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise KirakException("The webhook body is not UTF-8 text", code="INTEGRATION_WEBHOOK_BODY_INVALID",
                                 status_code=400) from exc
        set_request_context(request)
        result = await module.handle_webhook({
            "integration": name,
            "body": text,
            "headers": dict(request.headers),
            "method": request.method,
            "url": _public_url(module, request),
        })
        # A signed handshake (Zoom's url_validation) is answered with the provider's own JSON, not Kirak's envelope.
        handshake = (result.get("data") or {}).get("handshake")
        return JSONResponse(handshake if handshake is not None else result)

    @router.put("/{name}/connections/{connection_id}/site",
                openapi_extra=route_operation("integrations.set_site", path=_NAME_FILLS))
    async def set_site(name: str, connection_id: str, request: Request, payload: dict = Body(...)):
        set_request_context(request)
        return JSONResponse(await module.set_site({"integration": name, "connection_id": connection_id,
                                                   "site": payload.get("site")}))

    @router.post("/{name}/connections/{connection_id}/check",
                 openapi_extra=route_operation("integrations.check_connection", path=_NAME_FILLS))
    async def check_connection(name: str, connection_id: str, request: Request):
        set_request_context(request)
        return JSONResponse(await module.check_connection({"integration": name, "connection_id": connection_id}))

    return router

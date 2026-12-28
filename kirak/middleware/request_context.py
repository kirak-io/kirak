# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Request context middleware for correlation ID tracking

This middleware adds a unique request ID to every request for distributed tracing.
The request ID can be:
1. Provided in the X-Request-ID header, when a trusted proxy (rate_limit.trusted_proxy_ips) sent it
2. Auto-generated as a UUID otherwise

The request ID is:
- Stored in context variables for access throughout the request lifecycle
- Added to the response headers as X-Request-ID
- Available in logs via the RequestContextFilter
"""
import logging
import re
import uuid
from contextvars import ContextVar
from typing import Optional, Callable
from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

from kirak.core.context import reset_request_context, set_request_context
from kirak.core.utils.crud_rate_limit import app_trusts_proxy

logger = logging.getLogger(__name__)
_REQUEST_ID_RE = re.compile(r'^[a-zA-Z0-9-]{1,64}$')

# Context variables for request-scoped data
request_id_var: ContextVar[Optional[str]] = ContextVar('request_id', default=None)
user_id_var: ContextVar[Optional[str]] = ContextVar('user_id', default=None)
# Authenticated user for non-HTTP contexts (WebSocket, background tasks)
current_user_var: ContextVar[Optional[dict]] = ContextVar('current_user', default=None)


def get_request_id() -> Optional[str]:
    """Get the current request ID from context"""
    return request_id_var.get()


def set_request_id(request_id: str) -> None:
    """Set the request ID in context"""
    request_id_var.set(request_id)


def get_user_id() -> Optional[str]:
    """The signed-in caller's ID for this request, or None for a guest. Also read from the
    request, for middleware that runs after the route in another task."""
    user_id = user_id_var.get()
    if user_id is not None:
        return user_id
    from kirak.core.context import get_request_context
    request = get_request_context()
    return getattr(getattr(request, "state", None), _USER_ID_STATE, None)


def set_user_id(user_id: str) -> None:
    """Set the user ID in context"""
    user_id_var.set(user_id)


_USER_ID_STATE = "kirak_user_id"


def record_user_id(request: Request, user_id) -> None:
    """Record the caller the auth dependency resolved, for the log lines and the monitoring
    record of this request. A guest (no id) records nothing."""
    if user_id is None:
        return
    set_user_id(str(user_id))
    setattr(request.state, _USER_ID_STATE, str(user_id))


def get_current_user() -> Optional[dict]:
    """Get the authenticated user from context (set by WebSocket/background handlers)."""
    return current_user_var.get()


def set_current_user(user: dict) -> None:
    """Set the authenticated user in context for the current async task."""
    current_user_var.set(user)


def clear_request_context() -> None:
    """Clear all request context variables"""
    request_id_var.set(None)
    user_id_var.set(None)
    current_user_var.set(None)


def _from_trusted_proxy(request: Request) -> bool:
    state = getattr(request.scope.get("app"), "state", None)
    return app_trusts_proxy(request, getattr(state, "kirak", None))


class RequestContextMiddleware(BaseHTTPMiddleware):
    """Middleware to manage request context and correlation IDs.

    This middleware:
    1. Extracts or generates a unique request ID
    2. Stores it in context variables for the duration of the request
    3. Adds the request ID to response headers
    4. Cleans up context after request completion

    Usage:
        app.add_middleware(RequestContextMiddleware)
    """

    async def __call__(self, scope, receive, send):
        if scope["type"] == "websocket":
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        """Process each request and manage its context

        Args:
            request: The incoming FastAPI request
            call_next: The next middleware/handler in the chain

        Returns:
            Response with X-Request-ID header added
        """
        # A client's X-Request-ID is used only when a trusted proxy sent it; any other client id is
        # logged with the server's id, so the two can still be matched.
        client_rid = request.headers.get('X-Request-ID', '').strip()
        request_id = str(uuid.uuid4())
        if client_rid and _REQUEST_ID_RE.match(client_rid) and _from_trusted_proxy(request):
            request_id = client_rid
        elif client_rid:
            logger.info("[REQUEST] Client X-Request-ID not used: request_id=%s client_request_id=%r",
                        request_id, client_rid)

        # Store in context for access throughout request
        set_request_id(request_id)
        # The request is the current one for every route, Kirak's and the developer's own, so a
        # facade call anywhere in it runs as the caller (resolved once per request).
        request_token = set_request_context(request)

        try:
            # Process the request
            response = await call_next(request)

            # Add request ID to response headers
            response.headers['X-Request-ID'] = request_id

            return response

        finally:
            # Clean up context after request completes
            reset_request_context(request_token)
            clear_request_context()

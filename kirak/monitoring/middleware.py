# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
MonitoringMiddleware -- captures RED metrics for every HTTP request.

Registered unconditionally in kirak_instance.py, same pattern as
RequestContextMiddleware -- app.state.kirak/enabled_modules aren't resolved
until FastAPI's lifespan startup completes, so this can't be attached
conditionally at app-creation time. It is a true no-op until the
'monitoring' module is enabled.
"""

import time
import traceback
from typing import Optional

from starlette.middleware.base import BaseHTTPMiddleware

from ..middleware.request_context import get_request_id, get_user_id
from ..core.redact import redact_text

# Status the unhandled-exception handler in kirak_instance.py answers with.
_UNHANDLED_STATUS = 500


def _content_length(headers) -> Optional[int]:
    """Read Content-Length straight off a Request/Response header mapping.

    No ASGI send-wrapping needed since this middleware operates on
    Request/Response objects. Returns None for streaming responses (no
    Content-Length to read) -- an accepted v1 gap, not a bug.
    """
    value = headers.get("content-length")
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None


class MonitoringMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        kirak = getattr(request.app.state, "kirak", None)
        enabled = getattr(request.app.state, "enabled_modules", ())
        if kirak is None or "monitoring" not in enabled:
            return await call_next(request)  # zero overhead when disabled

        # Don't self-instrument: polling /monitoring/* (health checks, the
        # Studio dashboard) would otherwise pollute the app's own RED metrics.
        if request.url.path.startswith(f"/{kirak.monitoring.slug}"):
            return await call_next(request)

        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception as exc:
            kirak.monitoring.enqueue_error({
                "request_id": get_request_id(),
                "exception": type(exc).__name__,
                # An exception's own message can embed a secret the raising
                # code interpolated in (e.g. "invalid token {token}") --
                # unlike log lines, this never passes through a logger, so
                # RedactionFilter never sees it. Same redact_text() the
                # logging filter uses, applied directly here instead.
                "traceback": redact_text("".join(traceback.format_exception(exc))),
            })
            # The unhandled-exception handler (kirak_instance.py) answers 500
            # outside this middleware, so the response never comes back here.
            # Record the request as that 500, or crashes are missing from
            # 5xx_rate, /summary and /metrics.
            _enqueue_request(kirak, request, _UNHANDLED_STATUS, start, None)
            raise

        # call_next returns once the headers are ready; a streamed body (AI SSE, a
        # download) is still being sent. Stop the clock when the body is done, so
        # duration_ms covers the whole response. Everything else is read now, as
        # before (the request context is the handler's, not the sender's).
        record = _request_record(request, response.status_code, _content_length(response.headers))
        body = response.body_iterator

        async def timed_body():
            try:
                async for chunk in body:
                    yield chunk
            finally:  # also on a client disconnect or an error mid-stream
                if record is not None:
                    record["duration_ms"] = (time.perf_counter() - start) * 1000
                    kirak.monitoring.enqueue(record)

        response.body_iterator = timed_body()
        return response


def _enqueue_request(kirak, request, status_code: int, start: float, resp_bytes: Optional[int]) -> None:
    record = _request_record(request, status_code, resp_bytes)
    if record is None:
        return
    record["duration_ms"] = (time.perf_counter() - start) * 1000
    kirak.monitoring.enqueue(record)


def _request_record(request, status_code: int, resp_bytes: Optional[int]) -> Optional[dict]:
    """The http_requests row for this request, without duration_ms; None for a
    path that matched no route."""
    route = request.scope.get("route")
    # No matched route means Starlette never dispatched to any endpoint
    # (its own 404, not a handler-returned one) -- almost always a
    # scanner/bot probing a random path (e.g. /wp-includes/...). Each
    # distinct junk URL would otherwise become its own permanent "route"
    # row with unbounded cardinality, since there's nothing to group it
    # under. Genuine app 404s (a matched route whose handler returns 404)
    # are unaffected -- route is not None for those.
    if route is None:
        return None
    return {
        "request_id": get_request_id(), "method": request.method,
        "route": route.path,
        "path": request.url.path,
        "status_code": status_code,
        "user_id": get_user_id(),
        "req_bytes": _content_length(request.headers),
        "resp_bytes": resp_bytes,
    }

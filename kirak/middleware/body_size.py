# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Request body size limit.

The limit is counted on the bytes actually received, not on Content-Length, which a
chunked request leaves out. A declared size over the limit is refused before the body is
read; a body that grows past it while it is read stops with 413 PAYLOAD_TOO_LARGE.

The limit is kirak.json's max_body_mb (default 10 MB), except on paths a module registers
another limit for in app.state.body_size_limits (the storage upload routes take their
file / image size).
"""
from __future__ import annotations

from typing import Any, Dict

from fastapi import HTTPException

MAX_BODY_MB = 10  # kirak.json max_body_mb when it is not set
MAX_BODY_BYTES = MAX_BODY_MB * 1024 * 1024
PAYLOAD_TOO_LARGE = "PAYLOAD_TOO_LARGE"


def too_large_message(limit: int) -> str:
    return f"Request body too large: the limit is {limit} bytes"


def _limit_for(scope: Dict[str, Any], default: int) -> int:
    app = scope.get("app")
    limits = getattr(getattr(app, "state", None), "body_size_limits", None) or {}
    return limits.get(scope.get("path", ""), default)


def _declared_length(scope: Dict[str, Any]) -> int:
    for name, value in scope.get("headers", []):
        if name == b"content-length":
            try:
                return int(value)
            except ValueError:
                return -1
    return -1


class BodySizeLimitMiddleware:
    """Pure ASGI, so it can watch the body as it streams in (BaseHTTPMiddleware cannot)."""

    def __init__(self, app: Any, max_body_bytes: int = MAX_BODY_BYTES) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = _limit_for(scope, self.max_body_bytes)
        if _declared_length(scope) > limit:
            await self._refuse(scope, receive, send, limit)
            return

        received = 0

        async def limited_receive() -> Dict[str, Any]:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    # Raised where the route reads its body; the app's HTTPException
                    # handler turns it into the standard error envelope.
                    raise HTTPException(status_code=413, detail=too_large_message(limit))
            return message

        await self.app(scope, limited_receive, send)

    @staticmethod
    async def _refuse(scope: Dict[str, Any], receive: Any, send: Any, limit: int) -> None:
        from fastapi.responses import JSONResponse

        response = JSONResponse(status_code=413, content={
            "statusCode": 413, "status": "error", "error": PAYLOAD_TOO_LARGE,
            "message": too_large_message(limit), "data": None,
        })
        await response(scope, receive, send)

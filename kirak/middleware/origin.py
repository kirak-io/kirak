# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Origin-based DNS rebinding protection.

Browser requests always carry an Origin header; native clients, curl, and
server-to-server callers do not. Rejecting browser requests whose Origin is
not in the configured allowlist closes the DNS rebinding vector while leaving
all non-browser traffic unaffected.

CORS middleware does not cover this: a DNS rebinding page is same-origin to
the browser, so preflight never runs -- only the Origin the page sends gives
it away.

_origin_allowed() is shared by OriginValidationMiddleware (REST routes) and
kirak.mcp.server.admit() (MCP routes).
"""
from __future__ import annotations

import re
from typing import Any, Optional
from urllib.parse import urlsplit

from starlette.responses import JSONResponse


def _origin_of(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}".lower() if parts.scheme and parts.netloc else ""


def _origin_allowed(manifest: Any, origin: Optional[str]) -> bool:
    """Whether a browser page on this origin may call Kirak: base_url's own origin, and
    kirak.json cors.origins / cors.allow_origin_regex while cors is enabled. A request
    without Origin is not from a browser page: API clients send none."""
    if origin is None:
        return True
    if manifest is None:
        return False
    if origin.lower() == _origin_of(manifest.base_url):
        return True
    cors = manifest.cors
    if not cors.enabled:
        return False
    listed = {o.rstrip("/").lower() for o in cors.origins}
    if "*" in listed or origin.lower() in listed:
        return True
    return bool(cors.allow_origin_regex) and re.fullmatch(cors.allow_origin_regex, origin) is not None


def _get_origin(scope: Any) -> Optional[str]:
    for name, value in scope.get("headers", ()):
        if name == b"origin":
            return value.decode("latin-1")
    return None


class OriginValidationMiddleware:
    """Pure ASGI middleware. Rejects browser requests whose Origin is not in the
    configured allowlist, blocking DNS rebinding on REST routes. Requests without
    an Origin header (API clients, mobile apps, curl) are unaffected. A no-op
    when no manifest is configured."""

    def __init__(self, app: Any, manifest: Any = None) -> None:
        self.app = app
        self.manifest = manifest

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or self.manifest is None:
            await self.app(scope, receive, send)
            return
        origin = _get_origin(scope)
        if not _origin_allowed(self.manifest, origin):
            response = JSONResponse(
                status_code=403,
                content={
                    "statusCode": 403, "status": "error", "error": "PERMISSION_DENIED",
                    "message": f"Origin '{origin}' is not allowed; list it in kirak.json cors.origins",
                    "data": None,
                },
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

_SECURITY_HEADERS = (
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("X-XSS-Protection", "1; mode=block"),
    ("Referrer-Policy", "strict-origin-when-cross-origin"),
)
_HSTS = ("Strict-Transport-Security", "max-age=31536000")


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, hsts: bool = False):
        super().__init__(app)
        # HSTS makes browsers refuse plain HTTP to the host for a year, so it is sent only on request.
        self._headers = _SECURITY_HEADERS + ((_HSTS,) if hsts else ())

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        for header, value in self._headers:
            response.headers[header] = value
        return response

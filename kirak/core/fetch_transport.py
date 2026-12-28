# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
An httpx transport over the JavaScript fetch() of Cloudflare Workers (Pyodide).

The Workers runtime patches httpx to send through fetch(), but its patch drops the User-Agent header,
and APIs such as GitHub refuse a request without one. This transport calls fetch() itself with
every header of the request. Redirects come back as they are (redirect: "manual"), so httpx follows them
and kirak.core.http checks every hop. The response body is read whole: there is no streaming.
"""
from __future__ import annotations

from typing import Any, Optional

import httpx

# fetch() has already decoded the body, so httpx must not decode it again or check its length.
DECODED_HEADERS = frozenset({"content-encoding", "content-length"})


def _timeout_ms(request: httpx.Request) -> Optional[int]:
    """fetch() has one timeout for the whole call: the longest of the request's httpx timeouts."""
    values = [value for value in (request.extensions.get("timeout") or {}).values() if value is not None]
    return int(max(values) * 1000) if values else None


def _is_timeout(exc: Exception) -> bool:
    # AbortSignal.timeout() rejects fetch() with a DOMException named TimeoutError.
    return getattr(exc, "name", None) == "TimeoutError" or str(exc).startswith("TimeoutError")


class FetchTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        from js import AbortSignal, Object, Uint8Array, fetch
        from pyodide.ffi import JsException, to_js

        init: dict[str, Any] = {
            "method": request.method,
            "headers": [[name, value] for name, value in request.headers.multi_items()],
            "redirect": "manual",
        }
        body = await request.aread()
        if body:
            # to_js() gives bytes as a view of Python's memory, which can be reused before fetch()
            # reads it: the server then got other bytes than were sent (AWS: SignatureDoesNotMatch).
            copy = Uint8Array.new(len(body))
            copy.set(to_js(body))
            init["body"] = copy
        timeout_ms = _timeout_ms(request)
        if timeout_ms is not None:
            init["signal"] = AbortSignal.timeout(timeout_ms)
        try:
            response = await fetch(str(request.url), to_js(init, dict_converter=Object.fromEntries))
            content = (await response.arrayBuffer()).to_bytes()
        except JsException as exc:
            if _is_timeout(exc):
                raise httpx.ReadTimeout(str(exc), request=request) from exc
            raise httpx.ConnectError(str(exc), request=request) from exc
        headers = [(entry[0], entry[1]) for entry in response.headers.entries()
                   if entry[0].lower() not in DECODED_HEADERS]
        return httpx.Response(response.status, headers=headers, content=content, request=request)

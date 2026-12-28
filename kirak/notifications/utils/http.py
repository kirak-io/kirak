# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""HTTP helper shared by the REST-based notification providers, on kirak.core.http.

A failed send is the public provider error (kirak.core.http.provider_error): the channel's code
(EMAIL_ERROR, SMS_ERROR, ...), 400 when the provider refused what the caller sent, 502 when it is
down, rate-limited or refuses Kirak's credentials. The provider's own text goes to the log only."""

import logging
from typing import Any, Dict, List, Optional, Tuple

import httpx

from kirak.core import http
from kirak.core.exceptions import KirakException
from kirak.core.http import KIND_UNAVAILABLE, KIND_UNEXPECTED, kind_for_status, provider_error
from kirak.core.provider_check import provider_error_code

DEFAULT_TIMEOUT_SECONDS = 10.0

logger = logging.getLogger(__name__)


async def post(
    url: str,
    *,
    error_code: str,
    label: str,
    json: Optional[Any] = None,
    content: Optional[bytes] = None,
    data: Optional[Dict[str, Any]] = None,
    files: Optional[List[Tuple[str, Tuple[str, bytes, str]]]] = None,
    headers: Optional[Dict[str, str]] = None,
    auth: Optional[Tuple[str, str]] = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> httpx.Response:
    """
    POST once (a send is never repeated: it may have been delivered) and return the response.
    A connection failure or timeout raises the unavailable provider error; the caller decides
    what an HTTP error status means.
    """
    try:
        async with http.client(timeout=timeout, allowed_hosts=[httpx.URL(url).host]) as client:
            return await http.send(client, "POST", url, error_code=error_code, json=json, content=content,
                                   data=data, files=files, headers=headers, auth=auth)
    except http.GatewayUnavailable as e:
        raise failure(label, error_code, KIND_UNAVAILABLE,
                      "request timed out" if "timed out" in e.message else "request failed") from e


def error_detail(response: httpx.Response, body: Dict[str, Any], *messages: str) -> str:
    """A short description of a failed send: the first of the named body fields that is set,
    else the HTTP status."""
    for key in messages:
        if body.get(key):
            return str(body[key])
    return f"HTTP {response.status_code}"


def send_failure(label: str, error_code: str, response: httpx.Response, body: Dict[str, Any],
                 *message_keys: str, provider_code: Optional[Any] = None,
                 kind: Optional[str] = None) -> KirakException:
    """The public error for a send the provider refused. kind defaults to the one for the HTTP
    status (an error in a 2xx body is the caller's request); a provider passes its own when its
    error code says more, e.g. a refused token inside a 200 answer."""
    code = provider_code if provider_code is not None else provider_error_code(response)
    return failure(label, error_code, kind or kind_for_status(response.status_code),
                   error_detail(response, body, *message_keys), provider_status=response.status_code,
                   provider_code=str(code) if code is not None else None)


def failure(label: str, error_code: str, kind: str, detail: str, **fields: Any) -> KirakException:
    """Log the provider's own text and return the public error. An unexpected failure (a bug) shows no reason."""
    logger.warning(f"{label} send failed ({kind}): {detail}")
    return provider_error(error_code, kind, reason=None if kind == KIND_UNEXPECTED else detail, **fields)


def json_body(response: httpx.Response) -> Dict[str, Any]:
    """The response body as a dict, or an empty dict when it is not a JSON object."""
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}

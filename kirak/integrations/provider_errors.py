# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""What a provider's answer means, from its status, its RFC 6750 challenge and the profile's `api.errors`:

    code_path      where the provider's error name is in the body (default "error")
    success_path   a body field that is true on success, for providers that answer 200 for errors (Slack)
    errors_path    a body field that is a non-empty list on failure, for providers that answer 200 with a list
                   of errors (GraphQL)
    token_invalid  error names meaning the token is no longer good: refresh once, then reconnect
    scope_missing  error names meaning the grant lacks a scope: no refresh

One classification drives the client's refresh, the connection check, the save-key check and the proxy result,
so a provider's quirks are data in its profile, not code."""
import re
from dataclasses import dataclass
from typing import Any, Dict, Optional

import httpx

from .tokens import dotted

OK = "ok"
TOKEN_INVALID = "token_invalid"
SCOPE_MISSING = "scope_missing"
ERROR = "error"

DEFAULT_CODE_PATH = "error"
_BEARER_ERROR = re.compile(r'error="([^"]*)"')


@dataclass(frozen=True)
class Answer:
    kind: str
    code: Optional[str] = None
    named: bool = False  # the kind comes from a name the provider gave, not from the status alone


def bearer_error(response: httpx.Response) -> Optional[str]:
    """The error a response names in its RFC 6750 challenge: WWW-Authenticate: Bearer error="insufficient_scope"."""
    match = _BEARER_ERROR.search(response.headers.get("www-authenticate", ""))
    return match.group(1) if match else None


def needs_body(response: httpx.Response, errors: Dict[str, Any]) -> bool:
    """Whether classify() reads the body: for a refusal, or for every answer of a provider that reports errors
    in a 200. Other successful answers (a file download) are left unread."""
    return not response.is_success or bool(errors.get("success_path") or errors.get("errors_path"))


def _body(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _code(body: Any, errors: Dict[str, Any]) -> Optional[str]:
    value = dotted(body, errors.get("code_path") or DEFAULT_CODE_PATH)
    # A numeric code (Meta's 190, Smartsheet's 1002) is matched as its text, as a profile lists it.
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return value if isinstance(value, str) and value else None


def classify(response: httpx.Response, errors: Optional[Dict[str, Any]] = None) -> Answer:
    """The meaning of one answer. The body must have been read when needs_body() says so."""
    errors = errors or {}
    body = _body(response) if needs_body(response, errors) else None
    success_path = errors.get("success_path")
    failed = not response.is_success or (success_path is not None and dotted(body, success_path) is not True)
    errors_path = errors.get("errors_path")
    if errors_path is not None:
        listed = dotted(body, errors_path)
        failed = failed or (isinstance(listed, list) and len(listed) > 0)
    if not failed:
        return Answer(OK)
    challenge = bearer_error(response)
    code = _code(body, errors) or challenge
    if challenge == "insufficient_scope" or code in (errors.get("scope_missing") or ()):
        return Answer(SCOPE_MISSING, code, named=True)
    if challenge == "invalid_token" or code in (errors.get("token_invalid") or ()):
        return Answer(TOKEN_INVALID, code, named=True)
    if response.status_code == 401:
        return Answer(TOKEN_INVALID, code)
    return Answer(ERROR, code)

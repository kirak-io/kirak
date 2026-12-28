# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
The outbound HTTP layer shared by provider modules and integrations.

client() builds an httpx.AsyncClient with a timeout and a host allow-list: every request, and every
redirect hop, is checked before anything is sent, so a URL built from input cannot send credentials to
another host. send() retries rate limits, server errors and transport failures for idempotent methods,
honouring Retry-After (at most MAX_RETRIES retries, each wait capped at MAX_RETRY_WAIT_SECONDS).
classify() and request_json() map a response to the three error kinds payments already uses:

    unavailable  the gateway is down, rate-limited, refusing our credentials (502)
    rejected     the gateway refused the caller's input (400, or the gateway's own 4xx)
    unexpected   not a gateway failure at all (500)

Every message and reason that leaves this module is scrubbed with kirak.core.redact.

Retries are for idempotent methods only: a POST that timed out may have been processed, so it is never
sent twice unless the caller passes retry=True.
"""
from __future__ import annotations

import asyncio
import email.utils
import sys
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, Optional

import httpx

from kirak.__version__ import __version__
from kirak.core.exceptions import KirakException
from kirak.core.fetch_transport import FetchTransport
from kirak.core.redact import redact_text

DEFAULT_TIMEOUT_SECONDS = 15.0
MAX_RETRIES = 3
MAX_RETRY_WAIT_SECONDS = 60.0
BACKOFF_BASE_SECONDS = 1.0
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})
HOST_NOT_ALLOWED = "HOST_NOT_ALLOWED"
# Until the app sets its own (set_user_agent), outbound calls say at least that they come from Kirak, not
# python-httpx: services such as Reddit throttle generic agents hardest.
DEFAULT_USER_AGENT = f"Kirak/{__version__}"
_user_agent = DEFAULT_USER_AGENT
MAX_ERROR_BODY_CHARS = 1000
MAX_REASON_CHARS = 200
RATE_LIMITED = 429
CREDENTIAL_STATUSES = (401, 403)  # the gateway refusing our credentials: a configuration problem

KIND_UNAVAILABLE = "unavailable"
KIND_REJECTED = "rejected"
KIND_UNEXPECTED = "unexpected"
PUBLIC_MESSAGES = {
    KIND_UNAVAILABLE: "The provider is unavailable",
    KIND_REJECTED: "The provider rejected the request",
    KIND_UNEXPECTED: "Unexpected provider error",
}
PUBLIC_STATUS = {KIND_UNAVAILABLE: 502, KIND_REJECTED: 400, KIND_UNEXPECTED: 500}

# Pyodide on Cloudflare Workers: requests go through fetch_transport.
ON_WORKERS = sys.platform == "emscripten"

# Indirection so tests can skip real waiting.
_sleep = asyncio.sleep


class HostNotAllowed(KirakException):
    """A request to a host outside the allow-list. Raised by the client, never sent over HTTP."""

    def __init__(self, host: str, code: str = HOST_NOT_ALLOWED):
        super().__init__(f"Host {host} is not allowed for this request", code=code, status_code=500)
        self.host = host


class GatewayError(KirakException):
    """A failed outbound call. message and details keep the provider's text for the caller and the log;
    public() is what leaves Kirak: a fixed message, the status for its kind, and details with the kind
    and a short scrubbed reason, never the raw body."""

    def __init__(self, code: str, message: str, kind: str, details: Optional[Dict[str, Any]] = None,
                 reason: Optional[str] = None):
        super().__init__(redact_text(message), code=code, status_code=PUBLIC_STATUS[kind],
                         details=details or {})
        self.kind = kind
        self.reason = redact_text(reason)[:MAX_REASON_CHARS] if reason else None

    def public(self) -> KirakException:
        return provider_error(self.code, self.kind, reason=self.reason)


def kind_for_status(status: int) -> str:
    """The kind of a provider's refusal by its HTTP status: unavailable for a 429, a 5xx or refused credentials,
    rejected for any other status (another 4xx, or an error reported in a 2xx body)."""
    if status == RATE_LIMITED or status >= 500 or status in CREDENTIAL_STATUSES:
        return KIND_UNAVAILABLE
    return KIND_REJECTED


def provider_error(code: str, kind: str, *, reason: Optional[str] = None, **fields: Any) -> KirakException:
    """The public error for a failed provider call: a fixed message, the status for its kind, and details with
    the kind, a short scrubbed reason and the given provider fields (codes and statuses, never free text).
    Fields that are None are left out."""
    details: Dict[str, Any] = {"kind": kind}
    if reason:
        details["reason"] = redact_text(str(reason))[:MAX_REASON_CHARS]
    details.update({key: value for key, value in fields.items() if value is not None})
    return KirakException(PUBLIC_MESSAGES[kind], code=code, status_code=PUBLIC_STATUS[kind], details=details)


class GatewayUnavailable(GatewayError):
    """The outcome is unknown: a 5xx or 429, a timeout, another transport failure, or a 2xx body that is
    not JSON. The caller must treat it as unknown, not as refused."""

    def __init__(self, code: str, message: str, details: Optional[Dict[str, Any]] = None):
        super().__init__(f"{code}_UNAVAILABLE", message, KIND_UNAVAILABLE, details=details)


def transport() -> httpx.AsyncBaseTransport:
    """A transport a caller keeps to pool connections across clients: fetch() on Cloudflare Workers."""
    if ON_WORKERS:
        return FetchTransport()
    return httpx.AsyncHTTPTransport()


def user_agent_for(title: str = "", version: str = "", base_url: str = "", project_name: str = "") -> str:
    """The app's User-Agent: "<title or project name>/<version> (+<base_url>) Kirak/<version>". The base_url
    makes it unique per app (titles repeat: kirak.json's default is "Kirak API") and tells the service who to
    contact; without one, the project name stands in."""
    name = (title or project_name or "").strip()
    if name in ("", "Kirak API") and project_name:
        name = project_name.strip()
    # Header values must be one line of visible text: anything else is replaced.
    name = "".join(c if 32 < ord(c) < 127 and c not in '()<>@,;:\\"/[]?={}' else "-" for c in name)
    product = f"{name}/{version.strip() or '0'}" if name else ""
    contact = f" (+{base_url.rstrip('/')})" if base_url.startswith(("https://", "http://")) else ""
    return f"{product}{contact} {DEFAULT_USER_AGENT}".strip()


def set_user_agent(value: str) -> None:
    """The User-Agent every client made after this sends, unless a request sets its own."""
    global _user_agent
    _user_agent = value or DEFAULT_USER_AGENT


def user_agent() -> str:
    return _user_agent


def client(
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    allowed_hosts: Iterable[str] = (),
    host_error_code: str = HOST_NOT_ALLOWED,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    base_url: str = "",
    auth: Optional[httpx.Auth] = None,
    client_class: type = httpx.AsyncClient,
    trust_env: bool = True,
) -> httpx.AsyncClient:
    """An AsyncClient that sends only to allowed_hosts: exact hosts, and "*.domain" for the subdomains of a
    domain. The caller includes its own base host in allowed_hosts. Redirects stay off, as httpx has them
    by default; when a caller turns them on, every hop is still checked here. client_class lets a caller
    keep its own close behaviour (integrations share one transport between calls). trust_env=False stops httpx
    adding proxies and SSL_CERT_FILE from the environment (the AWS client applies botocore's rules instead)."""
    entries = [host.lower() for host in allowed_hosts]
    exact = {host for host in entries if not host.startswith("*.")}
    suffixes = tuple(host[1:] for host in entries if host.startswith("*."))

    async def _check_host(request: httpx.Request) -> None:
        host = (request.url.host or "").lower()
        if host not in exact and not host.endswith(suffixes):
            raise HostNotAllowed(host, code=host_error_code)

    if transport is None and ON_WORKERS:
        transport = FetchTransport()
    return client_class(timeout=timeout, transport=transport, event_hooks={"request": [_check_host]},
                        base_url=base_url, auth=auth, headers={"User-Agent": _user_agent}, trust_env=trust_env)


def _retry_after_seconds(value: Optional[str]) -> Optional[float]:
    """Seconds from a Retry-After header: a number of seconds, or an HTTP date. None when absent or bad."""
    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (when - datetime.now(timezone.utc)).total_seconds()


async def send(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    error_code: str,
    retry: Optional[bool] = None,
    max_retries: int = MAX_RETRIES,
    max_wait: Optional[float] = None,
    retry_delay: Optional[Callable[[httpx.Response, float], Optional[float]]] = None,
    **kw: Any,
) -> httpx.Response:
    """Send one request and return the final response. Rate limits, server errors, timeouts and transport
    failures are retried (Retry-After, else backoff) when retry is true; by default that is for idempotent
    methods only. When the retries are used up, a transport failure or timeout raises GatewayUnavailable,
    and a rate limit or server error is returned as it is. Non-2xx statuses are never raised here: classify()
    turns them into errors. max_wait, when given, bounds each wait and a Retry-After longer than it is not
    waited for (the response is returned), so a caller with someone waiting on the answer fails fast instead
    of stalling. retry_delay(response, wait) lets a caller that reads the provider's error body decide for a
    retryable status: the seconds to wait (still capped), or None to return the response without retrying
    (an exhausted quota will not recover in seconds)."""
    method = method.upper()
    should_retry = method in IDEMPOTENT_METHODS if retry is None else retry
    wait_cap = MAX_RETRY_WAIT_SECONDS if max_wait is None else max_wait
    attempt = 0
    while True:
        try:
            response = await client.request(method, url, **kw)
        except httpx.TransportError as exc:
            if not should_retry or attempt >= max_retries:
                if isinstance(exc, httpx.TimeoutException):
                    raise GatewayUnavailable(error_code, f"{error_code} request timed out") from exc
                raise GatewayUnavailable(error_code, f"{error_code} request failed: {redact_text(str(exc))}") from exc
            await _sleep(min(_backoff(attempt), wait_cap))
        else:
            if not should_retry or attempt >= max_retries or response.status_code not in RETRY_STATUSES:
                return response
            if max_wait is not None and (_retry_after_seconds(response.headers.get("retry-after")) or 0) > max_wait:
                return response
            wait = min(_wait_seconds(response, attempt), wait_cap)
            if retry_delay is not None:
                wait = retry_delay(response, wait)
                if wait is None:
                    return response
            await _sleep(min(wait, wait_cap))
        attempt += 1


def _backoff(attempt: int) -> float:
    return min(BACKOFF_BASE_SECONDS * (2 ** attempt), MAX_RETRY_WAIT_SECONDS)


def _wait_seconds(response: httpx.Response, attempt: int) -> float:
    wait = _retry_after_seconds(response.headers.get("retry-after"))
    if wait is None:
        wait = _backoff(attempt)
    return min(max(wait, 0.0), MAX_RETRY_WAIT_SECONDS)


def _body_reason(body: Any) -> Optional[str]:
    """The provider's own short message from a body, from the usual places (message, error.message,
    error.detail, error_description)."""
    if not isinstance(body, dict):
        return None
    error = body.get("error")
    candidates = [body.get("message"), body.get("error_description")]
    if isinstance(error, dict):
        candidates += [error.get("message"), error.get("detail")]
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def _parsed_or_text(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return response.text[:MAX_ERROR_BODY_CHARS]


def _scrub_body(body: Any) -> Any:
    """The body with every string in it scrubbed, keeping its shape: callers read fields of a JSON error body
    (a decline code, an issue name) to decide what to do."""
    if isinstance(body, str):
        return redact_text(body)
    if isinstance(body, dict):
        return {key: _scrub_body(value) for key, value in body.items()}
    if isinstance(body, list):
        return [_scrub_body(item) for item in body]
    return body


def classify(response: httpx.Response, error_code: str) -> httpx.Response:
    """Return a 2xx response unchanged; raise GatewayError or GatewayUnavailable for anything else.
    details["body"] is the parsed JSON body (or the text), scrubbed; public() never sends it."""
    if response.is_success:
        return response
    body = _parsed_or_text(response)
    details = {"status": response.status_code, "body": _scrub_body(body)}
    reason = _body_reason(body)
    if response.status_code == RATE_LIMITED or response.status_code >= 500:
        raise GatewayUnavailable(error_code, f"{error_code} error (HTTP {response.status_code})", details=details)
    if response.status_code in CREDENTIAL_STATUSES:
        raise GatewayError(f"{error_code}_ERROR", f"{error_code} refused the credentials (HTTP "
                           f"{response.status_code})", KIND_UNAVAILABLE, details=details, reason=reason)
    raise GatewayError(f"{error_code}_ERROR", f"{error_code} error (HTTP {response.status_code})",
                       KIND_REJECTED, details=details, reason=reason)


async def request_json(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    error_code: str,
    **kw: Any,
) -> Any:
    """send() and classify(), then the JSON body: None for a 204 or an empty 2xx body. A 2xx body that is
    not JSON raises GatewayUnavailable, because the request reached the provider and its outcome cannot be
    read."""
    response = classify(await send(client, method, url, error_code=error_code, **kw), error_code)
    if response.status_code == 204 or not response.content.strip():
        return None
    try:
        return response.json()
    except ValueError as exc:
        raise GatewayUnavailable(error_code, f"{error_code} returned a body that is not JSON") from exc

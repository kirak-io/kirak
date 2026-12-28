# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
JSON-over-HTTP helper shared by the REST-based vector providers (embedding and store), on kirak.core.http.

Retries rate limits (429), server errors (5xx) and connection failures with exponential backoff,
honouring Retry-After, up to max_retries, for every method: an embedding or an upsert by id is safe to
repeat. A 429 for an exhausted quota is not retried, except a Google quota whose RetryInfo delay is within
the backoff cap. Any other failure raises the public provider error (kirak.core.http.provider_error) with
the module's code, the provider's own message in details.reason and its HTTP status in
details.provider_status.
"""

import asyncio
import logging
from typing import Any, Dict, Optional

import httpx

from kirak.core import http
from kirak.core.http import KIND_UNAVAILABLE, kind_for_status, provider_error
from kirak.core.provider_check import provider_error_code

DEFAULT_MAX_RETRIES = 3
DEFAULT_TIMEOUT_SECONDS = 30.0
BACKOFF_MAX_SECONDS = 30.0
RATE_LIMITED = 429
# The 429 error OpenAI sends when the account is out of credit (error.type / error.code).
OPENAI_NO_QUOTA = "insufficient_quota"
# google.rpc error detail types: a quota violation, and the delay after which a retry may succeed.
GOOGLE_QUOTA_FAILURE = "type.googleapis.com/google.rpc.QuotaFailure"
GOOGLE_RETRY_INFO = "type.googleapis.com/google.rpc.RetryInfo"

# Indirection so tests can skip real waiting (Pinecone's index-ready poll).
_sleep = asyncio.sleep

logger = logging.getLogger(__name__)


async def request_json(
    method: str,
    url: str,
    *,
    label: str,
    error_code: str,
    json: Optional[Any] = None,
    params: Optional[Any] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_retries: int = DEFAULT_MAX_RETRIES,
) -> Dict[str, Any]:
    """Send a request and return its JSON object body ({} for an empty success body)."""
    async with http.client(timeout=timeout, allowed_hosts=[httpx.URL(url).host]) as client:
        try:
            response = await http.send(
                client, method, url, error_code=error_code, retry=True, max_retries=max_retries,
                max_wait=BACKOFF_MAX_SECONDS, retry_delay=_retry_wait, json=json, params=params, headers=headers,
            )
        except http.GatewayUnavailable as exc:
            logger.warning(f"{label} request failed: {exc.message}")
            reason = "request timed out" if "timed out" in exc.message else "request failed"
            raise provider_error(error_code, KIND_UNAVAILABLE, reason=reason) from exc
    return _parse(response, label, error_code)


def _retry_wait(response: httpx.Response, wait: float) -> Optional[float]:
    """For a retryable status: wait as core/http would, or None when a retry cannot succeed soon."""
    if response.status_code != RATE_LIMITED:
        return wait
    try:
        error = response.json().get("error")
    except (ValueError, AttributeError):
        return wait
    if not isinstance(error, dict):
        return wait
    if OPENAI_NO_QUOTA in (error.get("type"), error.get("code")):
        return None
    details = [d for d in error.get("details") or [] if isinstance(d, dict)]
    if not any(d.get("@type") == GOOGLE_QUOTA_FAILURE for d in details):
        return wait
    # A daily quota gives no RetryInfo, or a long one; only a short per-minute wait is worth it.
    delay = next((d.get("retryDelay") for d in details if d.get("@type") == GOOGLE_RETRY_INFO), None)
    try:
        seconds = float(str(delay).rstrip("s"))
    except ValueError:
        return None
    return seconds if 0 <= seconds <= BACKOFF_MAX_SECONDS else None


def _parse(response: httpx.Response, label: str, error_code: str) -> Dict[str, Any]:
    if response.is_success and not response.content:
        return {}
    try:
        body = response.json()
    except ValueError:
        body = None
    if response.is_success and isinstance(body, dict):
        return body
    reason = _error_message(body) or response.reason_phrase
    logger.warning(f"{label} error (HTTP {response.status_code}): {reason}")
    if response.is_success:
        # A 2xx whose body is not a JSON object: the request reached the provider, its answer is unreadable.
        raise provider_error(error_code, KIND_UNAVAILABLE, reason="unreadable answer",
                             provider_status=response.status_code)
    raise provider_error(error_code, kind_for_status(response.status_code), reason=reason,
                         provider_status=response.status_code, provider_code=provider_error_code(response))


def _error_message(body: Any) -> str:
    """Error text from {"error": {"message": ...}} (OpenAI, Gemini, Pinecone), {"error": "..."} (Ollama)
    or {"message": ...}."""
    if not isinstance(body, dict):
        return ""
    error = body.get("error")
    if isinstance(error, dict):
        return str(error.get("message", ""))
    return str(error or body.get("message") or "")

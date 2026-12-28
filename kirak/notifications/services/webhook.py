# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import asyncio
import hashlib
import hmac
import ipaddress
import json
import socket
import time
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from kirak.catalog.specs import notifications as _specs
from kirak.core.exceptions import KirakException
from kirak.core.provider_check import (
    CHECK_NOT_SUPPORTED,
    CREDENTIALS_MALFORMED,
    CREDENTIALS_MISSING,
    OFFLINE,
    CheckResult,
)

from ..providers.base import WebhookProvider
from ..utils.http import DEFAULT_TIMEOUT_SECONDS, post, send_failure

SIGNATURE_HEADER = "X-Kirak-Signature"
TIMESTAMP_HEADER = "X-Kirak-Timestamp"
URL_NOT_ALLOWED = "WEBHOOK_URL_NOT_ALLOWED"


def sign(secret: str, timestamp: str, body: bytes) -> str:
    """Signature value a receiver recomputes: sha256 HMAC over "<timestamp>.<raw body>"."""
    digest = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


class GenericWebhookProvider(WebhookProvider):
    """
    Signed JSON webhook. Body: {"event": ..., "data": ..., "timestamp": ...}.

    Config keys:
        url:                 default destination.
        allow_url_override:  let a call's "to" replace the url (default false; a
                             caller-supplied URL is a server-side request forgery risk).
        timeout:             seconds (default 10).
        secret_key:          secret read from env (optional). When set, every request
                             carries X-Kirak-Timestamp and X-Kirak-Signature.
    """

    TYPE_NAME = "generic"
    SECRET_FIELDS = _specs.GENERIC_WEBHOOK.secret_fields

    async def send(self, to: Optional[str], event: str, data: Dict[str, Any], **_kwargs: Any) -> Dict[str, Any]:
        url = self._destination(to)
        if to:
            await _check_public_url(url)
        timestamp = str(int(time.time()))
        body = json.dumps(
            {"event": event, "data": data, "timestamp": int(timestamp)},
            separators=(",", ":"), default=str,
        ).encode()
        headers = {"Content-Type": "application/json"}
        secret = self.config.get("secret_key")
        if secret:
            headers[TIMESTAMP_HEADER] = timestamp
            headers[SIGNATURE_HEADER] = sign(secret, timestamp, body)

        response = await post(
            url, content=body, headers=headers, error_code="WEBHOOK_ERROR", label="Webhook",
            timeout=float(self.config.get("timeout", DEFAULT_TIMEOUT_SECONDS)),
        )
        if response.status_code >= 300:
            raise send_failure("Webhook", "WEBHOOK_ERROR", response, {})
        # Every channel's result has an id; a webhook receiver answers with none
        return {"message": "Webhook delivered", "id": None, "status_code": response.status_code}

    def _check_offline(self) -> Optional[CheckResult]:
        url = self.config.get("url")
        if url and urlparse(url).scheme not in ("http", "https"):
            return CheckResult.failed(CREDENTIALS_MALFORMED, "url must start with http:// or https://", layer=OFFLINE)
        if not url and not self.config.get("allow_url_override"):
            return CheckResult.failed(CREDENTIALS_MISSING, "No url, and allow_url_override is off: every send "
                                                           "would fail", layer=OFFLINE)
        return None

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        # A receiver can only be tested by delivering to it, which a check must not do.
        return CheckResult.unverified(CHECK_NOT_SUPPORTED, "A webhook receiver can only be tested by sending to it; "
                                                           "only the url and settings were checked")

    def _destination(self, to: Optional[str]) -> str:
        if to and not self.config.get("allow_url_override"):
            raise KirakException(
                f"Webhook provider '{self.instance_name}' does not allow a per-call url "
                f"(set allow_url_override in its kirak.json entry)",
                code="WEBHOOK_URL_NOT_ALLOWED", status_code=400,
            )
        url = to or self.config.get("url")
        if not url and self.config.get("allow_url_override"):
            raise KirakException(
                f"Webhook provider '{self.instance_name}' has no url: pass the destination as to",
                code="MISSING_TO", status_code=400,
            )
        if not url:
            self._require("url")
        if urlparse(url).scheme not in ("http", "https"):
            raise KirakException(
                "Webhook url must start with http:// or https://", code="WEBHOOK_ERROR", status_code=400,
            )
        return url


async def _check_public_url(url: str) -> None:
    """A url passed with the call (allow_url_override) must be https and resolve only to public addresses,
    so a caller cannot make Kirak post to localhost, the private network or a cloud metadata endpoint.
    The url in kirak.json is the developer's own and is not checked."""
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise KirakException("A per-call webhook url must use https", code=URL_NOT_ALLOWED, status_code=400)
    try:
        answers = await asyncio.get_running_loop().getaddrinfo(parsed.hostname, parsed.port or 443,
                                                               type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as exc:
        raise KirakException("The webhook url's host could not be resolved", code=URL_NOT_ALLOWED,
                             status_code=400) from exc
    for answer in answers:
        address = ipaddress.ip_address(answer[4][0].split("%")[0])
        mapped = getattr(address, "ipv4_mapped", None)
        if not (mapped or address).is_global:
            raise KirakException("The webhook url points to a private or reserved address", code=URL_NOT_ALLOWED,
                                 status_code=400, details={"host": parsed.hostname})

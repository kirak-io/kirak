# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
The emails auth sends (verification, password reset, email change, account closed, one-time
code), and how
they go out:

    the app's own email provider (notifications module)  -> send_email with the kind's template
    else an email relay (URL and token both set)          -> POST {kind, to, params} to the relay
    else                                                  -> EMAIL_NOT_CONFIGURED

The relay lets a hosting platform deliver these emails for an app that has no email provider yet,
so its users can still verify their accounts. The relay writes the email itself from the kind and
params; the app sends no HTML.

    kirak.json auth.email_relay_url   where to POST
    KIRAK_AUTH_EMAIL_RELAY_TOKEN      sent as "Authorization: Bearer <token>"
"""
import os
from typing import Any, Dict
from urllib.parse import urlsplit

import httpx

from kirak.core import http
from kirak.core.exceptions import KirakException

# Each kind is also the name of the notifications template the app's own provider uses.
VERIFICATION = "verification"
RESET_PASSWORD = "reset_password"
EMAIL_CHANGE = "email_change"
EMAIL_CHANGED = "email_changed"
ACCOUNT_CLOSED = "account_closed"
OTP_CODE = "otp_code"

RELAY_TIMEOUT_SECS = 5.0
_TOO_MANY_REQUESTS = 429


def _has_own_provider(auth) -> bool:
    notifications = getattr(auth, "notifications", None)
    return notifications is not None and notifications.has_provider("email")


def _relay(auth) -> tuple[str, str] | None:
    manifest_auth = getattr(getattr(auth.kirak, "manifest", None), "auth", None)
    url = getattr(manifest_auth, "email_relay_url", "")
    token = os.getenv("KIRAK_AUTH_EMAIL_RELAY_TOKEN")
    return (url, token) if url and token else None


def auth_email_available(auth) -> bool:
    """True when send_auth_email has a way to send: the app's own email provider or a relay."""
    return _has_own_provider(auth) or _relay(auth) is not None


def _client(url: str) -> httpx.AsyncClient:
    # kirak.core.http: on Cloudflare Workers (Pyodide) a plain httpx client cannot open a connection
    return http.client(timeout=RELAY_TIMEOUT_SECS, allowed_hosts=[urlsplit(url).hostname or ""])


async def _send_to_relay(url: str, token: str, kind: str, to: str, params: Dict[str, Any]) -> Dict[str, Any]:
    try:
        async with _client(url) as client:
            response = await client.post(url, json={"kind": kind, "to": to, "params": params},
                                         headers={"Authorization": f"Bearer {token}"})
    except httpx.HTTPError as exc:
        raise KirakException(f"The email relay could not be reached: {type(exc).__name__}",
                             code="RELAY_UNAVAILABLE", status_code=502) from exc
    if response.is_success:
        return response.json() if response.content else {}
    try:
        error = (response.json() or {}).get("error") or {}
    except ValueError:
        error = {}
    relay_code = error.get("code") if isinstance(error, dict) else None
    message = (error.get("message") if isinstance(error, dict) else None) or f"HTTP {response.status_code}"
    if response.status_code == _TOO_MANY_REQUESTS:
        raise KirakException(f"The email relay's sending limit is reached: {message}",
                             code="RELAY_LIMIT_REACHED", status_code=429, details={"relay_code": relay_code})
    raise KirakException(f"The email relay refused the email: {message}", code="RELAY_SEND_FAILED",
                         status_code=502, details={"relay_code": relay_code, "status": response.status_code})


async def send_auth_email(auth, kind: str, to: str, params: Dict[str, Any]) -> Dict[str, Any]:
    """Send one auth email. Raises KirakException when it cannot be sent: EMAIL_NOT_CONFIGURED when
    there is no way to send, else the provider's or the relay's error."""
    if _has_own_provider(auth):
        return await auth.notifications.send_email({"to": to, "template_name": kind, "template_params": params})
    relay = _relay(auth)
    if relay is None:
        raise KirakException("No email provider or email relay is configured", code="EMAIL_NOT_CONFIGURED",
                             status_code=503)
    return await _send_to_relay(*relay, kind, to, params)

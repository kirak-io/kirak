# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
The second step of every sign-in when the user has MFA on.

    first factor accepted (password, social provider, texted code) and MFA on
      -> 403 MFA_REQUIRED with details.mfa_token; no tokens are issued
    POST /auth/mfa/challenge {mfa_token, code}
      -> the session the first step would have given

The token names the user and how the sign-in started (flow, platform, device token). It is
signed with a key only the app has (kirak/core/utils/signing.py), so it cannot be made or
changed, and it expires after TTL_SECONDS. A wrong code leaves it usable until then (wrong
codes count toward MFA_LOCKED); the first right code spends it.
"""
from __future__ import annotations

import secrets
import time
from datetime import datetime, timezone
from typing import Any, Dict

from kirak.core.exceptions import AuthenticationError, KirakException
from kirak.core.utils import signing

from . import mfa

TTL_SECONDS = 300
INVALID = "INVALID_MFA_TOKEN"


def issue(user_id: Any, **context: Any) -> str:
    body = {"u": user_id, "exp": int(time.time()) + TTL_SECONDS, "jti": secrets.token_urlsafe(16),
            **{key: value for key, value in context.items() if value}}
    return signing.pack(signing.MFA_CHALLENGE, body)


def _invalid() -> AuthenticationError:
    return AuthenticationError("This sign-in step is invalid or expired. Sign in again.", code=INVALID)


def read(token: str) -> Dict[str, Any]:
    """The token's claims. Raises INVALID_MFA_TOKEN when it is malformed, altered or expired."""
    body = signing.unpack(signing.MFA_CHALLENGE, token)
    if body is None or body.get("exp", 0) < time.time():
        raise _invalid()
    return body


def expires_at(claims: Dict[str, Any]) -> datetime:
    return datetime.fromtimestamp(claims["exp"], tz=timezone.utc)


def required(user_id: Any, **context: Any) -> KirakException:
    return KirakException(
        "MFA verification required: send a code from your authenticator app, or a backup code, with "
        "details.mfa_token to /auth/mfa/challenge.",
        code="MFA_REQUIRED", status_code=403, details={"mfa_token": issue(user_id, **context)})


async def gate(auth: Any, user_id: Any, **context: Any) -> None:
    """Raises MFA_REQUIRED, with a token for the second step, when the user has MFA on."""
    if await mfa.mfa_enabled(auth.kirak, user_id):
        raise required(user_id, **context)

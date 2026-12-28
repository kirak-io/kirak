# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Reopening an account its user closed, at sign-in, before its data is deleted.

    every sign-in path (password, MFA challenge, phone code, social), for a reopenable account:
      admit_before_mfa()   -> the closed account is not refused yet, so MFA can run
      ... password / code / provider checked, MFA answered ...
      offer_reopen()       -> 403 ACCOUNT_CLOSED with details.reopen_token; no tokens are issued
    POST /auth/reopen-account {reopen_token}
      -> the account is reopened and the session the sign-in would have given starts

An account is reopenable when its user closed it (closed_by is their own id), auth.account_reopen
is on and purge_at is still ahead. An account an admin or the system closed, or one only
deactivated, is refused as before: only an admin restores it (restore_account).

The token names the user and how the sign-in started; it is signed for this purpose only
(kirak/core/utils/signing.py), expires after TTL_SECONDS and is spent on use.
"""
from __future__ import annotations

import secrets
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from kirak.core.exceptions import AuthenticationError, KirakException
from kirak.core.utils import signing
from kirak.core.utils.serializer import datetime_text

from .account import check_can_sign_in

TTL_SECONDS = 600
INVALID = "INVALID_REOPEN_TOKEN"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _when(value: Any) -> Optional[datetime]:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    return None


def reopenable(auth: Any, user: Dict[str, Any]) -> bool:
    """Closed by its own user, reopening on, and its data not yet being deleted."""
    if not user.get("closed_at") or str(user.get("closed_by") or "") != str(user.get("id")):
        return False
    if not getattr(auth.config, "account_reopen", True):
        return False
    purge_at = _when(user.get("purge_at"))
    return purge_at is None or purge_at > _utc_now()


def admit_before_mfa(auth: Any, user: Dict[str, Any]) -> None:
    """check_can_sign_in for a sign-in path, except that a reopenable account passes, so its
    user proves every factor (MFA included) before offer_reopen() tells them it is closed."""
    if not reopenable(auth, user):
        check_can_sign_in(user)


def offer_reopen(auth: Any, user: Dict[str, Any], **context: Any) -> None:
    """Raises 403 ACCOUNT_CLOSED with a reopen token when the user may reopen the account.
    Called once every check of the sign-in has passed, just before tokens would be issued."""
    if not reopenable(auth, user):
        return
    body = {"u": user["id"], "exp": int(time.time()) + TTL_SECONDS, "jti": secrets.token_urlsafe(16),
            **{key: value for key, value in context.items() if value}}
    purge_at = _when(user.get("purge_at"))
    closed_at = _when(user.get("closed_at"))
    raise KirakException(
        "This account is closed. Send details.reopen_token to /auth/reopen-account to reopen it and sign in.",
        code="ACCOUNT_CLOSED", status_code=403, details={
            "reopen_token": signing.pack(signing.ACCOUNT_REOPEN, body),
            "reopen_expires_in": TTL_SECONDS,
            "closed_at": datetime_text(closed_at) if closed_at else None,
            "purge_at": datetime_text(purge_at) if purge_at else None,
        })


def read(token: str) -> Dict[str, Any]:
    """The token's claims. Raises INVALID_REOPEN_TOKEN when it is malformed, altered or expired."""
    body = signing.unpack(signing.ACCOUNT_REOPEN, token)
    if body is None or body.get("exp", 0) < time.time():
        raise AuthenticationError("This reopen step is invalid or expired. Sign in again.", code=INVALID)
    return body


def expires_at(claims: Dict[str, Any]) -> datetime:
    return datetime.fromtimestamp(claims["exp"], tz=timezone.utc)

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Browser social sign-in that returns to an app: the callback redirects to the app's
redirect_to with a one-time code, and the app exchanges the code for tokens.

    app --GET /auth/{provider}/login?redirect_to=...&code_challenge=...--> Kirak --> provider
    provider --> GET /auth/{provider}/callback --> Kirak: pipeline, then
                 302 redirect_to?code=<one-time code>
    app --POST /auth/token/exchange {code, code_verifier, redirect_to}--> tokens

redirect_to must be listed exactly in auth.redirect_urls, so a sign-in cannot be sent to
someone else's site. PKCE (RFC 7636, S256 only) binds the code to the app that started the
sign-in: a custom URL scheme can be claimed by any installed app, and an app that catches
the redirect does not have the code_verifier. The code works once, for CODE_TTL_SECONDS:
it is encrypted (nothing is stored when it is issued) and its id goes into the token
blacklist when it is used.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, Optional
from urllib.parse import urlencode

from cryptography.fernet import Fernet, InvalidToken

from kirak.auth.utils.token_blacklist import use_once
from kirak.core.exceptions import KirakException

PKCE_S256 = "S256"
CODE_TTL_SECONDS = 60
_CODE_PURPOSE = "sign_in_code"
# RFC 7636 section 4.1 (verifier) and 4.2 (S256 challenge: base64url of 32 bytes, no padding)
_VERIFIER = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")
_CHALLENGE = re.compile(r"^[A-Za-z0-9\-_]{43}$")


def check_sign_in_request(allowed: Iterable[str], redirect_to: str, code_challenge: str,
                          method: Optional[str]) -> None:
    """Refuse a login that asks to return to an app before the provider is contacted."""
    if redirect_to not in set(allowed or ()):
        raise KirakException(
            "redirect_to is not one of auth.redirect_urls in kirak.json.", code="INVALID_REDIRECT", status_code=400)
    if (method or PKCE_S256) != PKCE_S256:
        raise KirakException("code_challenge_method must be S256.", code="INVALID_REDIRECT", status_code=400)
    if not _CHALLENGE.match(code_challenge or ""):
        raise KirakException(
            "code_challenge is required with redirect_to: base64url(SHA-256(code_verifier)) without padding.",
            code="INVALID_REDIRECT", status_code=400)


def with_query(url: str, params: Dict[str, str]) -> str:
    """url with params added; auth.redirect_urls entries carry no query of their own."""
    return f"{url}?{urlencode(params)}"


def _challenge_of(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def issue_code(verification_key: str, user_id: Any, redirect_to: str, code_challenge: str,
               flow: Optional[str], platform: Optional[str]) -> str:
    """A one-time code the app exchanges for tokens: the sign-in, encrypted and authenticated
    with KIRAK_AUTH_VERIFICATION_KEY (Fernet), so nothing is stored until it is used. It holds
    the user id, not tokens: those are made at the exchange."""
    payload = {
        "id": secrets.token_urlsafe(16),
        "user_id": user_id,
        "redirect_to": redirect_to,
        "code_challenge": code_challenge,
        "flow": flow,
        "platform": platform,
    }
    return Fernet(verification_key).encrypt(json.dumps(payload, separators=(",", ":")).encode()).decode()


async def redeem_code(kirak: Any, verification_key: str, code: str, code_verifier: str,
                      redirect_to: str) -> Dict[str, Any]:
    """The sign-in a code stands for. Its id is recorded as used in the token blacklist
    before the verifier is checked, so a code is spent by any attempt and cannot be guessed
    at. Every failure reads the same to the caller."""
    if not code or not _VERIFIER.match(code_verifier or ""):
        raise _invalid_grant()
    try:
        record = json.loads(Fernet(verification_key).decrypt(code.encode(), ttl=CODE_TTL_SECONDS))
    except (InvalidToken, ValueError):
        raise _invalid_grant()
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=CODE_TTL_SECONDS)
    if not await use_once(kirak, f"{_CODE_PURPOSE}:{record.get('id')}", expires_at):
        raise _invalid_grant()
    if not hmac.compare_digest(_challenge_of(code_verifier), record.get("code_challenge") or ""):
        raise _invalid_grant()
    if redirect_to != record.get("redirect_to"):
        raise _invalid_grant()
    return record


def _invalid_grant() -> KirakException:
    return KirakException("The sign-in code is invalid, expired or already used. Sign in again.",
                          code="INVALID_GRANT", status_code=400)

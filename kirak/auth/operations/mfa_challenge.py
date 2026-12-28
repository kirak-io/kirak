# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
MFA challenge -- the second step of a sign-in for a user with MFA on (utils/mfa_challenge.py).

Expected params:
  mfa_token -- details.mfa_token from the MFA_REQUIRED answer of login, verify-otp, a social
               callback, mobile sign-in or the sign-in code exchange
  code      -- a code from one of the user's authenticators, or a backup code
  ip_address, user_agent -- set by the route from the request

Returns the session the first step would have given: user, accessToken, refreshToken,
expiresIn (and flow / platform of a social sign-in).
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from kirak.core.context import as_system
from kirak.core.exceptions import AuthenticationError, ValidationError

from ..utils import mfa, mfa_challenge
from ..utils.social import record_social_login
from ..utils.token_blacklist import use_once
from ..utils.validation import text_param
from .session import _start_session


async def _mfa_challenge(auth, model_name: str, params: Optional[Dict[str, Any]] = None,
                         current_user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    payload = params or {}
    token = text_param(payload, "mfa_token")
    code = text_param(payload, "code")
    if not token or not code:
        raise ValidationError("mfa_token and code are required")

    claims = mfa_challenge.read(token)
    user_id = claims["u"]
    with as_system():
        rows = (await auth.kirak.fetch("users", {
            "id": user_id,
            "deleted_at__is_null": True,
        }, limit=1)).get("data") or []
    if not rows:
        raise AuthenticationError("The account of this sign-in no longer exists.", code=mfa_challenge.INVALID)

    await mfa.check_code(auth, user_id, code)
    if not await use_once(auth.kirak, f"mfa_challenge:{claims['jti']}", mfa_challenge.expires_at(claims)):
        raise AuthenticationError("This sign-in step was already completed. Sign in again.",
                                  code=mfa_challenge.INVALID)
    await record_social_login(auth.kirak, user_id, claims.get("device_token"))
    return await _start_session(auth, rows[0], payload.get("ip_address"), payload.get("user_agent"),
                                flow=claims.get("flow"), platform=claims.get("platform"), mfa_passed=True)

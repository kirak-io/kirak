# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Starting a session for a user who has proved who they are: social sign-in, the MFA challenge
and reopening an account. Apart from social_login.py so that MFA and reopening do not import
the social sign-in stack (social-core, requests), which an app without a social provider never
loads (startup memory).
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from ..utils import mfa_challenge
from ..utils.jwt import access_token_expire_seconds, generate_access_token, generate_refresh_token
from ..utils.reopen import admit_before_mfa, offer_reopen
from ..utils.social import build_user_response, create_auth_token


async def _start_session(auth: Any, user: Dict[str, Any], ip_address: Optional[str],
                         user_agent: Optional[str], flow: Optional[str] = None,
                         platform: Optional[str] = None, mfa_passed: bool = False) -> Dict[str, Any]:
    """Access and refresh tokens for a signed-in user, the refresh token stored. A user with MFA
    on gets MFA_REQUIRED instead, until the challenge is answered (mfa_passed)."""
    admit_before_mfa(auth, user)
    if not mfa_passed:
        await mfa_challenge.gate(auth, user["id"], flow=flow, platform=platform)
    offer_reopen(auth, user, flow=flow, platform=platform)
    algorithm = auth.config.jwt_algorithm
    expires_seconds = access_token_expire_seconds(auth.config)
    expires_days = auth.config.refresh_token_expire_days
    access_token = generate_access_token(user, expires_seconds=expires_seconds, algorithm=algorithm)
    refresh_token = generate_refresh_token(user, expires_days=expires_days, algorithm=algorithm)

    await create_auth_token(
        kirak=auth.kirak,
        user_id=user["id"],
        token=refresh_token,
        expires_days=expires_days,
        ip_address=ip_address,
        user_agent=user_agent,
        logger=auth.logger,
    )
    return build_user_response(user, refresh_token, access_token, expires_in=expires_seconds,
                               flow=flow, platform=platform)

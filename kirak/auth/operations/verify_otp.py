# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import hashlib
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict

from fastapi import HTTPException
from kirak.core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException, ValidationError, AuthenticationError

from ..utils import mfa_challenge
from ..utils.reopen import admit_before_mfa, offer_reopen
from ..utils.datetime import get_current_utc
from ..utils.jwt import access_token_expire_seconds, generate_access_token, generate_refresh_token
from ..utils.otp import require_sign_in_channel, sign_in_destination, verify_and_get_user
from ..utils.validation import text_param


def prepare_response_data(user_data: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "user_id": user_data["id"],
        "first_name": user_data.get("first_name"),
        "last_name": user_data.get("last_name"),
        "email": user_data.get("email"),
        "phone_number": user_data.get("phone_number"),
        "role": user_data.get("role", "user"),
        "is_active": user_data.get("is_active", True),
        "created_at": user_data.get("created_at"),
        "last_login_at": datetime.now(timezone.utc).isoformat(),
    }


async def _verify_otp(
    auth,
    model_name: str,
    params: Dict[str, Any] | None = None,
    current_user=None,
) -> Dict[str, Any]:
    """
    Sign in with a one-time code from request_otp.

    Expected params:
    - phone_number or email: str (required, the one the code was sent to)
    - otp: str (required)
    - ip_address: str (optional)
    - user_agent: str (optional)
    """
    payload = params or {}
    channel, destination = sign_in_destination(payload)
    otp = text_param(payload, "otp")
    auth.logger.debug("[VERIFY_OTP] Processing OTP verification for %s: %s***", channel, destination[:4])
    ip_address = payload.get("ip_address")
    user_agent = payload.get("user_agent")

    if not otp:
        raise ValidationError("OTP is required")
    require_sign_in_channel(auth, channel)

    is_valid, user_data, error_message = await verify_and_get_user(auth, channel, destination, otp)

    if not is_valid:
        raise AuthenticationError(error_message or "Invalid or expired OTP", code="INVALID_OTP")
    admit_before_mfa(auth, user_data)
    # A code proves the phone or address, not a second factor: MFA still asks for its own code.
    await mfa_challenge.gate(auth, user_data["id"])
    offer_reopen(auth, user_data)

    try:
        algorithm = auth.config.jwt_algorithm
        access_expire_seconds = access_token_expire_seconds(auth.config)
        refresh_expires_days = auth.config.refresh_token_expire_days
        access_token = generate_access_token(user_data, expires_seconds=access_expire_seconds, algorithm=algorithm)
        refresh_token = generate_refresh_token(user_data, expires_days=refresh_expires_days, algorithm=algorithm)
        refresh_expires_at = get_current_utc() + timedelta(days=refresh_expires_days)

        # Access tokens are not persisted -- only refresh tokens are stored.
        # Logout ends the session at the next refresh; access token revocation is in token_revocation.
        refresh_token_hash = hashlib.sha256(refresh_token.encode()).hexdigest()
        now = datetime.now(timezone.utc)

        with as_system():
            refresh_result = await auth.kirak.create("auth_tokens", {
                "user_id": user_data["id"],
                "token_hash": refresh_token_hash,
                "token_type": "refresh",
                "ip_address": ip_address,
                "user_agent": user_agent,
                "expires_at": refresh_expires_at,
                "family_id": str(uuid.uuid4()),
            })

        if refresh_result.get("statusCode") != 200:
            raise KirakException("Failed to create refresh token",
                                 code="INTERNAL_ERROR", status_code=500)

        with as_system():
            update_result = await auth.kirak.update("users", {"id": user_data["id"]}, {"last_login_at": now})

        if update_result.get("statusCode") != 200:
            raise KirakException("Failed to update user login time",
                                 code="INTERNAL_ERROR", status_code=500)

        return create_success_response(
            data={
                "user": prepare_response_data(user_data),
                "accessToken": access_token,
                "refreshToken": refresh_token,
                "expiresIn": access_expire_seconds,
            },
            message="Signed in with the code",
        )

    except (HTTPException, KirakException):
        raise

    except Exception as e:
        auth.logger.error("[VERIFY_OTP] Error: %s", e)
        raise KirakException("An unexpected error occurred during OTP verification",
                             code="INTERNAL_ERROR", status_code=500)

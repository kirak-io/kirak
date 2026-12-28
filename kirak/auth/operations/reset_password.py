# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import hashlib
import os
from typing import Dict, Any

from fastapi import HTTPException
from kirak.core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException, ValidationError
from kirak.monitoring.audit import emit_audit_event

from ..utils.password import (
    DEFAULT_BCRYPT_ROUNDS,
    compare_passwords,
    hash_password,
    validate_password_requirements,
    validate_reset_token,
)
from ..utils.connected_apps import end_connected_apps
from ..utils.token_revocation import forget_cached_api_keys, revoke_access_tokens
from ..utils.validation import string_param

_INVALID_TOKEN_MSG = "Reset link is invalid or has already been used"


async def _reset_password(auth, model_name: str, params: Dict[str, Any] | None = None,
                         current_user = None) -> Dict[str, Any]:
    """
    Reset password using token from email

    Expected params:
    - token: str (required) - Reset token from email
    - new_password: str (required) - New password
    - confirm_password: str (required) - Confirm new password
    """

    auth.logger.debug("[RESET_PASSWORD] Processing password reset")
    payload = params or {}

    try:
        # Validate inputs
        token = string_param(payload, 'token')
        new_password = string_param(payload, 'new_password')
        confirm_password = string_param(payload, 'confirm_password')

        if not all([token, new_password, confirm_password]):
            raise ValidationError("Token, new password and confirm password are required")

        # Validate password match
        is_match, error_message = compare_passwords(new_password, confirm_password)
        if not is_match:
            raise ValidationError(error_message)

        # Validate password requirements
        auth_cfg = getattr(getattr(auth, "kirak", None), "manifest", None)
        auth_cfg = getattr(auth_cfg, "auth", None)
        is_valid, error_message = validate_password_requirements(
            new_password,
            complexity_enabled=getattr(auth_cfg, "password_complexity", True),
        )
        if not is_valid:
            raise KirakException(error_message, code="WEAK_PASSWORD", status_code=400)

        # Validate reset token (signature + expiry)
        decrypted_data, error = validate_reset_token(token, os.getenv('KIRAK_AUTH_VERIFICATION_KEY'))
        if error:
            raise KirakException(error, code="INVALID_RESET_TOKEN", status_code=400)

        user_id = decrypted_data["user_id"]
        email = decrypted_data["email"]
        jti = decrypted_data.get("jti")

        # Verify the token has not already been used (one-time-use enforcement).
        # Tokens issued before this fix will not have a jti and are rejected.
        if not jti:
            raise KirakException(_INVALID_TOKEN_MSG, code="INVALID_RESET_TOKEN", status_code=400)

        jti_hash = hashlib.sha256(jti.encode()).hexdigest()
        with as_system():
            token_record = await auth.kirak.fetch("auth_tokens", {
                "user_id": user_id,
                "token_hash": jti_hash,
                "token_type": "password_reset",
            })
        if token_record.get("statusCode") != 200 or not token_record.get("data"):
            auth.logger.warning("[RESET_PASSWORD] Reset token already used or not found for user_id=%s", user_id)
            raise KirakException(_INVALID_TOKEN_MSG, code="INVALID_RESET_TOKEN", status_code=400)

        with as_system():
            update_result = await auth.kirak.update("users", {"id": user_id, "email": email}, {
                "password": await hash_password(
                        new_password, rounds=getattr(auth_cfg, "bcrypt_rounds", DEFAULT_BCRYPT_ROUNDS)),
            })

        if update_result.get("statusCode") != 200:
            raise KirakException("Failed to update password",
                                 code="INTERNAL_ERROR", status_code=500)

        await forget_cached_api_keys(auth, user_id)
        # Invalidate all tokens for this user (including the used reset token jti).
        with as_system():
            await auth.kirak.destroy("auth_tokens", {"user_id": user_id})
        await end_connected_apps(auth, user_id)
        await revoke_access_tokens(auth, [user_id])

        emit_audit_event("auth.password_reset", actor_id=str(user_id))
        return create_success_response(data={}, message="Password has been reset successfully")

    except (HTTPException, KirakException):
        raise

    except Exception as e:
        auth.logger.error(f"[RESET_PASSWORD] Unexpected error: {str(e)}", exc_info=True)
        raise KirakException("An unexpected error occurred",
                             code="INTERNAL_ERROR", status_code=500)

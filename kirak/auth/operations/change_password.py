# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import Dict, Any
from ..utils.password import (
    verify_password,
    hash_password,
    DEFAULT_BCRYPT_ROUNDS,
    validate_password_requirements,
    compare_passwords,
    BCRYPT_AVAILABLE
)
from ..utils.connected_apps import end_connected_apps
from ..utils.token_revocation import revoke_access_tokens
from ..utils.validation import string_param
from ...core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.redact import payload_shape
from kirak.core.exceptions import (
    KirakException,
    ValidationError,
    AuthenticationError,
    NotFoundError,
)
from kirak.monitoring.audit import emit_audit_event

async def _change_password(auth, model_name: str, params: Dict[str, Any] | None = None, current_user = None) -> Dict[str, Any]:
    """
    Change user password with verification of current password

    Expected params:
    - current_password: str (required)
    - new_password: str (required)
    - confirm_password: str (required)

    Requires: Authorization header with valid access token
    """
    auth.logger.debug(f"[CHANGE_PASSWORD] Initial params {payload_shape(params)}")
    payload = params or {}
    # The router passes the JWT caller as _kirak_caller; direct calls from app code use current_user.
    current_user = payload.get("_kirak_caller") or current_user

    try:
        # Check bcrypt availability
        if not BCRYPT_AVAILABLE:
            auth.logger.error("[CHANGE_PASSWORD] bcrypt not available")
            raise KirakException(
                "bcrypt library not installed. Install with: pip install bcrypt",
                code="INTERNAL_ERROR", status_code=500)

        # dispatch() has already validated the JWT and populated current_user
        user_id = current_user.get("user_id") if current_user else None
        if not user_id:
            raise AuthenticationError("Authentication required")
        auth.logger.debug(f"[CHANGE_PASSWORD] user_id from dispatch: {user_id}")

        # Validate required fields
        current_password = string_param(payload, 'current_password')
        new_password = string_param(payload, 'new_password')
        confirm_password = string_param(payload, 'confirm_password')

        if not all([current_password, new_password, confirm_password]):
            raise ValidationError(
                "Current password, new password, and confirm password are required")

        # Validate new password matches confirmation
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

        try:
            with as_system():
                fetch_result = await auth.kirak.fetch("users", {"id": user_id}, limit=1)

            if not fetch_result.get("data"):
                raise NotFoundError("User not found")

            stored_hash = fetch_result["data"][0]["password"]

            # Verify current password
            if not await verify_password(current_password, stored_hash):
                auth.logger.warning(f"[CHANGE_PASSWORD] Invalid current password for user_id: {user_id}")
                emit_audit_event(
                    "auth.password_change.failure",
                    actor_id=str(user_id),
                    metadata={"reason": "wrong_current_password"},
                )
                raise AuthenticationError("Current password is incorrect", code="INVALID_CREDENTIALS")

            # Hash new password
            new_password_hash = await hash_password(
                new_password, rounds=getattr(auth_cfg, "bcrypt_rounds", DEFAULT_BCRYPT_ROUNDS))

            # Update password, sign out every session and end the connected apps; API keys are not tied to the password
            # and stay valid (revoke them with /auth/api-keys/revoke)
            with as_system():
                await auth.kirak.update("users", {"id": user_id}, {"password": new_password_hash})
            with as_system():
                await auth.kirak.destroy("auth_tokens", {"user_id": user_id, "token_type": "refresh"})
            await end_connected_apps(auth, user_id)
            await revoke_access_tokens(auth, [user_id])

            auth.logger.info(f"[CHANGE_PASSWORD] Password successfully changed for user_id: {user_id}")
            emit_audit_event("auth.password_change.success", actor_id=str(user_id))
            return create_success_response(data={}, message="Password successfully changed")

        except KirakException:
            raise
        except Exception as db_error:
            auth.logger.error(f"[CHANGE_PASSWORD] Database error: {str(db_error)}", exc_info=True)
            raise KirakException(
                "Database error occurred while changing password",
                code="DATABASE_ERROR", status_code=500)

    except KirakException:
        raise
    except Exception as e:
        auth.logger.error(f"[CHANGE_PASSWORD] Unexpected error: {str(e)}", exc_info=True)
        raise KirakException(
            "An unexpected error occurred while changing password",
            code="INTERNAL_ERROR", status_code=500)

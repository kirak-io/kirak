# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Logout operation - Invalidate user authentication tokens
Supports: single token logout, logout from all devices, logout other devices
"""
import hashlib
from typing import Dict, Any, Optional
from fastapi import HTTPException
from kirak.core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.redact import payload_shape
from kirak.core.exceptions import KirakException, ValidationError, NotFoundError
from kirak.monitoring.audit import emit_audit_event
from ..utils.connected_apps import OAUTH_REFRESH, end_connected_apps
from ..utils.token_revocation import revoke_access_tokens
from ..utils.validation import text_param


async def _logout(
    auth,
    model_name: str,
    params: Optional[Dict[str, Any]] = None,
    current_user=None
) -> Dict[str, Any]:
    """
    Logout user by deleting authentication token(s): the session's refresh tokens, so no
    new access token can be issued. An access token already issued stays valid until it
    expires (the access token lifetime); there is no per-request revocation lookup.

    Expected params:
    - token: str (required) - refresh token of the session to sign out
    - logout_type: str (optional) - Type of logout:
        * "single" (default) - Logout current device only
        * "all" - Logout from all devices, and end the connected apps
        * "others" - Logout from all other devices except current

    Returns:
        Dict with success status
    """
    auth.logger.debug(f"[LOGOUT] Initial params {payload_shape(params)}")
    payload = params or {}

    try:
        # Get token and logout type from params
        token = text_param(payload, 'token')
        logout_type = text_param(payload, 'logout_type').lower() or 'single'

        auth.logger.debug(f"[LOGOUT] Processing logout request (type: {logout_type})")

        if not token:
            raise ValidationError("Authentication token is required")

        # Validate logout type
        valid_logout_types = ['single', 'all', 'others']
        if logout_type not in valid_logout_types:
            raise ValidationError(
                f"Invalid logout_type. Must be one of: {', '.join(valid_logout_types)}")

        # Check if Kirak is available
        if not hasattr(auth, 'kirak') or auth.kirak is None:
            auth.logger.error(f"[LOGOUT] Kirak instance not available")
            raise KirakException("Kirak instance not configured",
                                 code="INTERNAL_ERROR", status_code=500)

        # Hash the token to match stored hash
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        auth.logger.debug(f"[LOGOUT] Token hash generated")

        # First, get user_id from the token
        auth.logger.debug(f"[LOGOUT] Fetching token info to get user_id")
        with as_system():
            token_info = await auth.kirak.fetch("auth_tokens", {
                "token_hash": token_hash,
                # A connected app's token is not a session: it must not sign its user out.
                "token_type__ne": OAUTH_REFRESH,
            }, limit=1)

        if token_info.get("statusCode") != 200 or not token_info.get("data"):
            auth.logger.warning(f"[LOGOUT] Token not found in database")
            raise NotFoundError("Token not found or already invalidated")

        user_id = token_info["data"][0]["user_id"]
        family_id = token_info["data"][0].get("family_id")
        auth.logger.debug(f"[LOGOUT] User ID: {user_id}")

        # A session is a refresh token family; other tokens (API keys) have no family.
        if family_id:
            current = {"user_id": user_id, "family_id": family_id}
            not_current = {"family_id__ne": family_id}
        else:
            current = {"token_hash": token_hash}
            not_current = {"token_hash__ne": token_hash}

        # Perform logout based on type
        if logout_type == 'single':
            # Delete only the current session
            delete_result = await _destroy_sessions(auth, current)
            message = "Logout successful"

        elif logout_type == 'all':
            # Delete all sessions of this user and end their connected apps; API keys are not
            # sessions and stay valid
            delete_result = await _destroy_sessions(auth, {
                "user_id": user_id, "token_type": "refresh",
            })
            await end_connected_apps(auth, user_id)
            await revoke_access_tokens(auth, [user_id])
            message = "Logged out from all devices successfully"

        elif logout_type == 'others':
            # Delete all sessions of this user except the current one; API keys stay valid
            delete_result = await _destroy_sessions(auth, {
                "user_id": user_id, "token_type": "refresh", **not_current,
            })
            _n = delete_result.get("data", {}).get("deleted_count", 0) if delete_result.get("statusCode") == 200 else 0
            auth.logger.debug(f"Logged out from {_n} other device(s)")
            message = f"Logged out from {_n} other device(s) successfully"


        # Check result
        if delete_result.get("statusCode") == 200:
            deleted_count = delete_result.get("data", {}).get("deleted_count", 0)

            if deleted_count > 0:
                auth.logger.info(f"[LOGOUT] Successfully invalidated {deleted_count} token(s) (type: {logout_type})")
                emit_audit_event("auth.logout", actor_id=str(user_id),
                                 metadata={"logout_type": logout_type, "deleted_tokens": deleted_count})
                return create_success_response(
                    data={
                        "deleted_tokens": deleted_count,
                        "logout_type": logout_type
                    },
                    message=message,
                )
            else:
                auth.logger.warning(f"[LOGOUT] No tokens found to delete")
                raise NotFoundError("No tokens found to invalidate")
        else:
            auth.logger.error(f"[LOGOUT] Failed to delete token: {delete_result.get('message')}")
            raise KirakException("Failed to invalidate token(s)",
                                 code="INTERNAL_ERROR", status_code=500)

    except (HTTPException, KirakException):
        raise

    except Exception as e:
        auth.logger.error(f"[LOGOUT] Unexpected error: {str(e)}", exc_info=True)
        raise KirakException(
            "An unexpected error occurred during logout. Please try again.",
            code="INTERNAL_ERROR", status_code=500)


async def _destroy_sessions(auth, where: Dict[str, Any]) -> Dict[str, Any]:
    """Delete the tokens matching `where`. The result counts the live ones only: rotated
    refresh tokens (kept for reuse detection) are deleted too, but are not sessions."""
    with as_system():
        await auth.kirak.destroy("auth_tokens", {**where, "rotated_at__is_not_null": True})
        return await auth.kirak.destroy("auth_tokens", {**where, "rotated_at__is_null": True})

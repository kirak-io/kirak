# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import asyncio
import time
from typing import Dict, Any
from fastapi import HTTPException
from kirak.core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException, ValidationError
from kirak.monitoring.audit import emit_audit_event
from ..utils.auth_email import RESET_PASSWORD, auth_email_available, send_auth_email
from ..utils.validation import text_param

# Minimum response time (seconds) for all code paths -- prevents timing-based
# email enumeration by ensuring found and not-found paths take equal time.
_MIN_RESPONSE_SECS = 0.5

# Neutral message used for every path that gets past validation, so a caller
# cannot tell whether the email address is registered or whether sending worked.
_NEUTRAL_MSG = "If your email is registered, you will receive reset instructions"


async def _try_reset_link(auth, args: Dict[str, Any]) -> tuple[bool, Dict[str, Any]]:
    """Call generate_verification_link, tolerating a raised KirakException or a
    returned error dict. Returns (ok, result)."""
    try:
        result = await auth.generate_verification_link(args)
    except KirakException as exc:
        return False, {"error": exc.code}
    ok = result.get("status") == "success" or bool(result.get("success"))
    return ok, result


async def _send_reset_email(auth, user: Dict[str, Any], email: str) -> None:
    """
    Generate the reset link and email it. Every failure is logged and swallowed
    on purpose: this only runs for registered addresses, so raising or answering
    differently would let a caller find out which addresses are registered.
    """
    try:
        # Generate reset link (routed through dispatch so hooks fire)
        link_ok, reset_result = await _try_reset_link(auth, {
            "user_id": user["id"],
            "email": email,
            "type": "password_reset"
        })

        if not link_ok:
            auth.logger.error(f"[RESET_REQUEST] Failed to generate reset link: {reset_result.get('error')}")
            return

        if not auth_email_available(auth):
            auth.logger.warning("[RESET_REQUEST] No email provider or email relay configured -- reset email not sent")
            return

        await send_auth_email(auth, RESET_PASSWORD, email, {
            "user_name": user.get("first_name") or email.split('@')[0],
            "reset_link": reset_result["data"]["secure_link"]
        })
    except KirakException as e:
        auth.logger.error(f"[RESET_REQUEST] Reset email not sent: {e.message} ({e.code})")
    except Exception as e:
        auth.logger.error(f"[RESET_REQUEST] Unexpected error sending reset email: {str(e)}", exc_info=True)


async def _request_reset_password(auth, model_name: str, params: Dict[str, Any] | None = None,
                                current_user = None) -> Dict[str, Any]:
    """
    Request password reset and send reset link email

    Expected params:
    - email: str (required) - User's email address
    """

    auth.logger.debug("[RESET_REQUEST] Starting password reset request")
    payload = params or {}
    _start = time.monotonic()

    try:
        email = text_param(payload, 'email').lower()

        if not email:
            raise ValidationError("Email address is required")

        # Check if user exists
        with as_system():
            user_result = await auth.kirak.fetch("users", {
                "email": email,
                "deleted_at__is_null": True
            })

        user_data = user_result.get("data")
        if not user_data or not isinstance(user_data, list) or len(user_data) == 0:
            # Don't reveal if email exists
            return create_success_response(data={}, message=_NEUTRAL_MSG)

        # Get the first user from the list
        user = user_data[0]

        await _send_reset_email(auth, user, email)
        emit_audit_event("auth.password_reset_requested", actor_id=str(user["id"]))

        return create_success_response(data={}, message=_NEUTRAL_MSG)

    except (HTTPException, KirakException):
        raise

    except Exception as e:
        auth.logger.error(f"[RESET_REQUEST] Unexpected error: {str(e)}", exc_info=True)
        raise KirakException("An unexpected error occurred",
                             code="INTERNAL_ERROR", status_code=500)

    finally:
        # Pad all code paths to a minimum duration so callers cannot infer
        # whether the email address exists from response latency.
        _elapsed = time.monotonic() - _start
        _remaining = _MIN_RESPONSE_SECS - _elapsed
        if _remaining > 0:
            await asyncio.sleep(_remaining)

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Verify the signed-in user's email address with an emailed code, for apps where a link is
awkward (a mobile app: the link opens a browser, not the app). The verification link
(verify_email) keeps working beside it.

    POST /auth/verify-email/request-code   email a code to the account's address
    POST /auth/verify-email/code {code}    mark the address verified
"""
from typing import Any, Dict

from kirak.core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import AuthenticationError, KirakException, ValidationError

from ..utils.otp import CHANNEL_EMAIL, PURPOSE_VERIFY_EMAIL, consume_code, issue_code
from ..utils.validation import text_param


def _caller_id(payload: Dict[str, Any], current_user) -> Any:
    # The router passes the JWT caller as _kirak_caller; direct calls from app code use current_user.
    caller = payload.get("_kirak_caller") or current_user or {}
    user_id = caller.get("user_id") or caller.get("id")
    if not user_id:
        raise AuthenticationError("Authentication required")
    return user_id


async def _unverified_user(auth, user_id: Any) -> Dict[str, Any]:
    with as_system():
        result = await auth.kirak.fetch("users", {"id": user_id, "deleted_at__is_null": True}, limit=1)
    user = (result.get("data") or [None])[0]
    if not user:
        raise AuthenticationError("Authentication required")
    if not user.get("email"):
        raise ValidationError("The account has no email address to verify")
    if user.get("is_verified"):
        raise KirakException("This email address is already verified.", code="EMAIL_ALREADY_VERIFIED",
                             status_code=409)
    return user


async def _request_email_verification_code(auth, model_name: str, params: Dict[str, Any] | None = None,
                                           current_user=None) -> Dict[str, Any]:
    """Email a code that verifies the signed-in user's address."""
    user_id = _caller_id(params or {}, current_user)
    user = await _unverified_user(auth, user_id)
    await issue_code(auth, CHANNEL_EMAIL, user["email"], PURPOSE_VERIFY_EMAIL, user_id=user_id)
    return create_success_response(data={}, message="Verification code sent")


async def _verify_email_code(auth, model_name: str, params: Dict[str, Any] | None = None,
                             current_user=None) -> Dict[str, Any]:
    """Mark the signed-in user's address verified with the code request_email_verification_code sent."""
    payload = params or {}
    user_id = _caller_id(payload, current_user)
    code = text_param(payload, "code")
    if not code:
        raise ValidationError("code is required")
    user = await _unverified_user(auth, user_id)
    # The code is kept under the address it went to: once the address changes, it stops working.
    if not await consume_code(auth, CHANNEL_EMAIL, user["email"], code, PURPOSE_VERIFY_EMAIL, user_id=user_id):
        raise AuthenticationError("Invalid or expired code", code="INVALID_OTP")
    with as_system():
        await auth.kirak.update("users", {"id": user["id"]}, {"is_verified": True})
    return create_success_response(data={"user_id": user["id"], "email": user["email"], "is_verified": True},
                                   message="Email verified successfully")

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Add a phone number to the signed-in user's account, once a texted code proves it is theirs.

The number is stored only after the code is checked: a number taken on trust would let anyone
put someone else's phone on their account and then share that account with the phone's owner
when they sign in by OTP.
"""
from typing import Any, Dict

from kirak.core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import AuthenticationError, KirakException, ValidationError
from kirak.monitoring.audit import emit_audit_event

from ..utils.otp import CHANNEL_SMS, PURPOSE_LINK_PHONE, consume_code, issue_code
from ..utils.validation import phone_param, text_param


def _caller_id(payload: Dict[str, Any], current_user) -> int:
    # The router passes the JWT caller as _kirak_caller; direct calls from app code use current_user.
    caller = payload.get("_kirak_caller") or current_user or {}
    user_id = caller.get("user_id")
    if not user_id:
        raise AuthenticationError("Authentication required")
    return user_id


async def _ensure_phone_free(auth, phone_number: str, user_id: str) -> None:
    """409 when another account has the number. Deleted accounts count: the column is unique."""
    with as_system():
        result = await auth.kirak.fetch("users", {"phone_number": phone_number}, limit=1)
    owners = [row["id"] for row in result.get("data") or []]
    if owners and owners[0] != user_id:
        raise KirakException("This phone number belongs to another account",
                             code="PHONE_IN_USE", status_code=409)


async def _request_phone_link(auth, model_name: str, params: Dict[str, Any] | None = None,
                              current_user=None) -> Dict[str, Any]:
    """Text a code that adds phone_number to the signed-in user's account."""
    payload = params or {}
    user_id = _caller_id(payload, current_user)
    phone_number = phone_param(payload)
    if not phone_number:
        raise ValidationError("Phone number is required")

    await _ensure_phone_free(auth, phone_number, user_id)
    await issue_code(auth, CHANNEL_SMS, phone_number, PURPOSE_LINK_PHONE, user_id=user_id)
    return create_success_response(data={}, message="OTP sent successfully")


async def _verify_phone_link(auth, model_name: str, params: Dict[str, Any] | None = None,
                             current_user=None) -> Dict[str, Any]:
    """Check the code from request_phone_link and store the number on the caller's account."""
    payload = params or {}
    user_id = _caller_id(payload, current_user)
    phone_number = phone_param(payload)
    otp = text_param(payload, "otp")
    if not phone_number or not otp:
        raise ValidationError("Phone number and OTP are required")

    # Checked before the code is used up, so the user can retry after the number is freed.
    await _ensure_phone_free(auth, phone_number, user_id)
    if not await consume_code(auth, CHANNEL_SMS, phone_number, otp, PURPOSE_LINK_PHONE, user_id=user_id):
        raise AuthenticationError("Invalid or expired OTP", code="INVALID_OTP")

    with as_system():
        result = await auth.kirak.update("users", {"id": user_id}, {"phone_number": phone_number})
    if result.get("statusCode") != 200:
        raise KirakException("Failed to save the phone number", code="INTERNAL_ERROR", status_code=500)

    emit_audit_event("auth.phone_linked", actor_id=str(user_id))
    return create_success_response(data={"user_id": user_id, "phone_number": phone_number},
                                   message="Phone number added")

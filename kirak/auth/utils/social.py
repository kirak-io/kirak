# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Social authentication utility functions using Kirak CRUD engine.
"""
import secrets
import hashlib
import uuid
from typing import Dict, Any, Optional
from datetime import timedelta

from .jwt import generate_access_token, generate_refresh_token
from .datetime import get_current_utc
from kirak.core.context import as_system
from kirak.core.error_response import create_success_response


def generate_state_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def record_social_login(kirak, user_id: Any, device_token: Optional[str] = None) -> None:
    """Store the sign-in time, and the device's push token when the app sent one."""
    update_data: Dict[str, Any] = {"last_login_at": get_current_utc()}
    if device_token:
        update_data["device_token"] = device_token

    with as_system():
        await kirak.update("users", {"id": user_id}, update_data)


async def create_auth_token(
    kirak,
    user_id: str,
    token: str,
    expires_days: int = 14,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
    logger=None,
) -> None:
    """Persist a refresh token record via Kirak CRUD."""
    token_hash = hash_token(token)
    expires_at = get_current_utc() + timedelta(days=expires_days)

    with as_system():
        await kirak.create("auth_tokens", {
            "user_id": user_id,
            "token_hash": token_hash,
            "token_type": "refresh",
            "ip_address": ip_address,
            "user_agent": user_agent,
            "expires_at": expires_at,
            "family_id": str(uuid.uuid4()),
        })

    if logger:
        logger.debug(f"[SOCIAL_AUTH] Auth token created for user_id: {user_id}")


def public_user(user: Dict[str, Any]) -> Dict[str, Any]:
    """The user fields a social sign-in response shows."""
    return {
        "user_id": user["id"],
        "email": user["email"],
        "first_name": user.get("first_name"),
        "last_name": user.get("last_name"),
        "phone_number": user.get("phone_number", ""),
        "role": user.get("role", "user"),
        "is_verified": user.get("is_verified", True),
        "last_login_at": get_current_utc().isoformat(),
    }


def build_user_response(
    user: Dict[str, Any],
    refresh_token: str,
    access_token: str,
    expires_in: int,
    flow: Optional[str] = None,
    platform: Optional[str] = None,
) -> Dict[str, Any]:
    """Build standardised user response for social login (canonical envelope)."""
    data: Dict[str, Any] = {
        "user": public_user(user),
        "accessToken": access_token,
        "refreshToken": refresh_token,
        "expiresIn": expires_in,
    }
    if flow:
        data["flow"] = flow
    if platform:
        data["platform"] = platform
    return create_success_response(data=data, message="Login successful")

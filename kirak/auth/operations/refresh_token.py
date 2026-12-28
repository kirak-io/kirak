# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Refresh Token operation - Generate new access token using refresh token
Implements token rotation for enhanced security
"""
import hashlib
from datetime import timedelta
from typing import Dict, Any, Optional
from fastapi import HTTPException

from ..utils.account import check_can_sign_in
from ..utils.jwt import access_token_expire_seconds, decode_token, generate_access_token, generate_refresh_token
from ..utils.datetime import make_timezone_aware, get_current_utc
from ..utils.validation import text_param
from kirak.core.context import as_system
from kirak.core.utils.db_conn import transaction
from kirak.core.error_response import create_success_response
from kirak.core.redact import payload_shape
from kirak.monitoring.audit import emit_audit_event
from kirak.core.exceptions import (
    KirakException,
    ValidationError,
    AuthenticationError,
    NotFoundError,
)


async def _refresh_token(
    auth,
    model_name: str,
    params: Optional[Dict[str, Any]] = None,
    current_user=None
) -> Dict[str, Any]:
    """
    Generate new access and refresh tokens using a valid refresh token
    Implements refresh token rotation - old token is marked rotated, new one joins its family.
    A rotated token used again after refresh_token_reuse_interval_seconds was copied:
    the whole family (that sign-in's session) is revoked.

    Expected params:
    - refreshToken: str (required)
    - ip_address: str (optional)
    - user_agent: str (optional)

    Returns:
        Dict with success status, new access token, and new refresh token
    """
    auth.logger.debug(f"[REFRESH_TOKEN] Initial params {payload_shape(params)}")
    payload = params or {}

    try:
        refresh_token = text_param(payload, 'refreshToken')
        ip_address = payload.get('ip_address')
        user_agent = payload.get('user_agent')

        if not refresh_token:
            raise ValidationError("Refresh token is required")

        # Check if Kirak is available
        if not hasattr(auth, 'kirak') or auth.kirak is None:
            auth.logger.error(f"[REFRESH_TOKEN] Kirak instance not available")
            raise KirakException("Kirak instance not configured",
                                 code="INTERNAL_ERROR", status_code=500)

        # Decode and verify refresh token
        try:
            decoded_token = decode_token(refresh_token, token_type="refresh")
            user_id = decoded_token.get("sub")

            auth.logger.debug(f"[REFRESH_TOKEN] Token decoded for user_id: {user_id}")
        except Exception as e:
            auth.logger.warning(f"[REFRESH_TOKEN] Invalid or expired token: {str(e)}")
            raise AuthenticationError("Invalid or expired refresh token", code="INVALID_TOKEN")

        # Verify refresh token exists in database and is not revoked
        refresh_token_hash = hashlib.sha256(refresh_token.encode()).hexdigest()
        
        auth.logger.debug(f"[REFRESH_TOKEN] Verifying token in database")
        with as_system():
            token_result = await auth.kirak.fetch("auth_tokens", {
                "token_hash": refresh_token_hash,
                "token_type": "refresh",
                "user_id": user_id,
            }, limit=1)

        if token_result.get("statusCode") != 200 or not token_result.get("data"):
            auth.logger.warning(f"[REFRESH_TOKEN] Refresh token not found or revoked")
            raise AuthenticationError(
                "Refresh token not found or has been revoked", code="TOKEN_REVOKED")

        token_data = token_result["data"][0]
        token_id = token_data["id"]
        
        # Check if token has expired (double-check with database)
        expires_at = make_timezone_aware(token_data.get('expires_at'))
        if expires_at and expires_at < get_current_utc():
            auth.logger.warning(f"[REFRESH_TOKEN] Token expired at {expires_at}")
            raise AuthenticationError("Refresh token has expired", code="TOKEN_EXPIRED")

        family_id = token_data.get("family_id")
        rotated_at = make_timezone_aware(token_data.get("rotated_at"))
        reuse_interval = timedelta(seconds=auth.config.refresh_token_reuse_interval_seconds)
        if rotated_at and get_current_utc() - rotated_at > reuse_interval:
            await _revoke_family(auth, user_id, family_id)
            raise AuthenticationError(
                "Refresh token not found or has been revoked", code="TOKEN_REVOKED")

        # Fetch user data
        auth.logger.debug(f"[REFRESH_TOKEN] Fetching user data for user_id: {user_id}")
        with as_system():
            user_result = await auth.kirak.fetch("users", {
                "id": user_id,
                "deleted_at__is_null": True,
            }, limit=1)

        if user_result.get("statusCode") != 200 or not user_result.get("data"):
            auth.logger.error(f"[REFRESH_TOKEN] User not found: {user_id}")
            raise NotFoundError("User not found")

        user_data = user_result["data"][0]

        check_can_sign_in(user_data)

        # Generate new access token
        algorithm = auth.config.jwt_algorithm
        expires_seconds = access_token_expire_seconds(auth.config)
        expires_days = auth.config.refresh_token_expire_days
        access_token = generate_access_token(user_data, expires_seconds=expires_seconds, algorithm=algorithm)
        access_expires_at = get_current_utc() + timedelta(seconds=expires_seconds)
        refresh_expires_at = get_current_utc() + timedelta(days=expires_days)
        access_token_hash = hashlib.sha256(access_token.encode()).hexdigest()

        # Generate new refresh token (token rotation)
        new_refresh_token = generate_refresh_token(user_data, expires_days=expires_days, algorithm=algorithm)
        new_refresh_token_hash = hashlib.sha256(new_refresh_token.encode()).hexdigest()

        # Atomic token rotation: create the new token, then mark the old one rotated (kept
        # until it expires so a later reuse is recognised). Both run in one transaction so a
        # mid-flight failure rolls back and the client can retry safely; auth_tokens hooks run
        # for both. A token already rotated (a retry within the reuse interval) keeps its first
        # rotated_at.
        auth.logger.debug(f"[REFRESH_TOKEN] Rotating refresh token for token_id: {token_id}")
        new_token = {
            # The row's id, not the JWT `sub` (a string, which PostgreSQL refuses here)
            "user_id": user_data["id"], "token_hash": new_refresh_token_hash, "token_type": "refresh",
            "ip_address": ip_address, "user_agent": user_agent, "expires_at": refresh_expires_at,
            "family_id": family_id,
        }
        if auth.kirak.db.dialect.supports_transactions:
            async with transaction(auth.kirak.db):
                await _rotate(auth, token_id, new_token)
        else:
            # No transactions: mark the old token rotated first. A failed create then leaves it rotated
            # but within the reuse interval, so the client's retry still succeeds; the other
            # order could leave both tokens usable for good.
            await _rotate(auth, token_id, new_token, mark_first=True)

        auth.logger.info(f"[REFRESH_TOKEN] Token rotation successful for user_id: {user_id}")
        return create_success_response(
            data={
                "accessToken": access_token,
                "refreshToken": new_refresh_token,
                "expiresIn": int((access_expires_at - get_current_utc()).total_seconds())
            },
            message="Tokens refreshed successfully",
        )

    except (HTTPException, KirakException):
        raise

    except Exception as e:
        auth.logger.error(f"[REFRESH_TOKEN] Unexpected error: {str(e)}", exc_info=True)
        raise KirakException("An unexpected error occurred during token refresh",
                             code="INTERNAL_ERROR", status_code=500)


async def _rotate(auth, token_id: Any, new_token: Dict[str, Any], mark_first: bool = False) -> None:
    """Create the new refresh token and mark the old one rotated (a token already rotated
    keeps its first rotated_at)."""
    async def mark_rotated():
        await auth.kirak.update("auth_tokens", {
            "id": token_id,
            "rotated_at__is_null": True,
        }, {"rotated_at": get_current_utc()})

    with as_system():
        if mark_first:
            await mark_rotated()
        await auth.kirak.create("auth_tokens", new_token)
        if not mark_first:
            await mark_rotated()


async def _revoke_family(auth, user_id: Any, family_id: Optional[str]) -> None:
    """End the session a reused refresh token belongs to: delete every token of its family."""
    auth.logger.warning(
        f"[REFRESH_TOKEN] Rotated refresh token reused for user_id: {user_id}; "
        f"revoking its session (family {family_id})")
    with as_system():
        await auth.kirak.destroy("auth_tokens", {
            "user_id": user_id, "token_type": "refresh", "family_id": family_id,
        })
    emit_audit_event("auth.refresh_reuse_detected", actor_id=str(user_id), metadata={"family_id": family_id})
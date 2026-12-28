# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import hashlib
import json
import os
import uuid
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, Optional

from cryptography.fernet import Fernet
from kirak.core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.redact import payload_shape
from kirak.core.exceptions import KirakException, ValidationError, NotFoundError
from ..utils.validation import text_param


def verification_link_problem(base_url: str) -> Optional[str]:
    """Why verification and reset links cannot be built, or None when they can."""
    if not base_url:
        return "base_url is not set in kirak.json"
    if not os.getenv('KIRAK_AUTH_VERIFICATION_KEY'):
        return "KIRAK_AUTH_VERIFICATION_KEY is not set"
    return None


async def _generate_verification_link(auth, model_name: str, params: dict | None = None, current_user=None) -> dict:
    """
    Generate encrypted secure link for email verification or password reset

    Expected params:
    - user_id: str (required)
    - email: str (required)
    - type: str (required) - either 'email_verification' or 'password_reset'
    """

    auth.logger.debug(f"[SECURE_LINK] Initial params {payload_shape(params)}")
    payload = params or {}

    try:
        user_id = payload.get('user_id')
        email = text_param(payload, 'email').lower()
        link_type = text_param(payload, 'type').lower()

        if not all([user_id, email, link_type]):
            raise ValidationError("User ID, email and type are required")

        if link_type not in ['email_verification', 'password_reset']:
            raise ValidationError(
                "Type must be either 'email_verification' or 'password_reset'")

        # Validate required env vars before hitting the DB
        key = os.getenv('KIRAK_AUTH_VERIFICATION_KEY')
        base_url = auth.kirak.manifest.base_url
        if not key:
            auth.logger.error("[SECURE_LINK] KIRAK_AUTH_VERIFICATION_KEY is not set")
            raise KirakException("Verification key is not configured",
                                 code="INTERNAL_ERROR", status_code=500)
        if not base_url:
            auth.logger.error("[SECURE_LINK] base_url is not set in kirak.json")
            raise KirakException("Base URL is not configured",
                                 code="INTERNAL_ERROR", status_code=500)

        try:
            with as_system():
                user_result = await auth.kirak.fetch("users", {
                    "id": user_id,
                    "email": email,
                    "deleted_at__is_null": True
                })

            user_rows = user_result.get("data") or []
            if not user_rows:
                raise NotFoundError("User not found")

            user = user_rows[0]

            # For email verification, check if already verified
            if link_type == 'email_verification' and user.get("is_verified"):
                raise ValidationError("Email is already verified")

        except KirakException:
            raise
        except Exception as db_error:
            auth.logger.error(f"[SECURE_LINK] Database error fetching user: {str(db_error)}", exc_info=True)
            raise KirakException("Error fetching user during link generation",
                                 code="DATABASE_ERROR", status_code=500)

        # Create token data with expiration.
        # password_reset tokens include a `jti` (unique ID) so they can be
        # tracked in auth_tokens and rejected after first use.
        expires_at = datetime.now(timezone.utc) + timedelta(
            hours=24 if link_type == "email_verification" else 1
        )
        token_data: dict = {
            "user_id": user_id,
            "email": email,
            "type": link_type,
            "exp": expires_at.timestamp(),
        }
        if link_type == "password_reset":
            token_data["jti"] = str(uuid.uuid4())

        # Encrypt token data using appropriate key
        f = Fernet(key)
        token = f.encrypt(json.dumps(token_data).encode()).decode()

        # For password_reset, persist the jti hash so the token can be
        # invalidated after first use.
        if link_type == "password_reset":
            jti_hash = hashlib.sha256(token_data["jti"].encode()).hexdigest()
            try:
                with as_system():
                    await auth.kirak.create("auth_tokens", {
                        "user_id": user_id,
                        "token_hash": jti_hash,
                        "token_type": "password_reset",
                        "expires_at": expires_at,
                    })
            except Exception as db_err:
                auth.logger.error("[SECURE_LINK] Failed to store reset token jti: %s", db_err)
                raise KirakException("Failed to issue reset token",
                                     code="DATABASE_ERROR", status_code=500)

        # Generate appropriate link
        if link_type == 'email_verification':
            verify_page_url = (auth.kirak.manifest.auth.verify_email_page_url
                               or f"{base_url}{auth.mount_path}/verify-email")
            secure_link = f"{verify_page_url}?token={token}"
        else:
            frontend_forgot_password_url = (auth.kirak.manifest.auth.forgot_password_page_url
                                            or f"{base_url}{auth.mount_path}/forgot-password")
            secure_link = f"{frontend_forgot_password_url}?token={token}"

        return create_success_response(
            data={"secure_link": secure_link, "type": link_type},
            message="Secure link generated successfully",
        )

    except KirakException:
        raise
    except Exception as e:
        auth.logger.error(f"[SECURE_LINK] Unexpected error: {str(e)}", exc_info=True)
        raise KirakException("An unexpected error occurred",
                             code="INTERNAL_ERROR", status_code=500)

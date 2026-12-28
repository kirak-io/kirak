# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Login operation - User authentication using Kirak queries
"""
import hashlib
import uuid
from datetime import timedelta
from typing import Dict, Any, Optional
from fastapi import HTTPException

from ..utils.reopen import admit_before_mfa, offer_reopen
from ..utils.password import DEFAULT_BCRYPT_ROUNDS, hash_password, verify_password
from ..utils.validation import string_param, text_param
from kirak.core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import (
    KirakException,
    ValidationError,
    AuthenticationError,
)

# Lazy dummy hashes for timing equalization -- one per cost, generated on first use.
# Prevents email enumeration: non-existent email path runs bcrypt at the cost users are
# hashed with (auth.bcrypt_rounds), just like the wrong-password path, so both take ~same time.
_DUMMY_BCRYPT_HASHES: Dict[int, str] = {}


async def _get_dummy_hash(rounds: int) -> str:
    if rounds not in _DUMMY_BCRYPT_HASHES:
        _DUMMY_BCRYPT_HASHES[rounds] = await hash_password("kirak-timing-guard", rounds=rounds)
    return _DUMMY_BCRYPT_HASHES[rounds]
from ..utils.jwt import access_token_expire_seconds, generate_access_token, generate_refresh_token
from ..utils.datetime import make_timezone_aware, get_current_utc
from kirak.monitoring.audit import emit_audit_event


async def _login(
    auth,
    model_name: str,
    params: Optional[Dict[str, Any]] = None,
    current_user=None
) -> Dict[str, Any]:
    """
    Authenticate user and generate access and refresh tokens

    Expected params:
    - email: str (required)
    - password: str (required)
    - device_token: str (optional)
    - ip_address: str (optional)
    - user_agent: str (optional)

    Returns:
        Dict with success status, user data, access token, and refresh token
    """
    payload = params or {}
    email = text_param(payload, "email").lower()
    auth.logger.debug("[LOGIN] Processing login request for email: %s***", email[:3])

    try:
        # Validate required fields
        password = string_param(payload, 'password')
        device_token = text_param(payload, 'device_token')
        mfa_code = text_param(payload, "mfa_code")
        ip_address = payload.get('ip_address')
        user_agent = payload.get('user_agent')

        auth.logger.debug("[LOGIN] Processing login for email: %s***", email[:3])

        if not email or not password:
            raise ValidationError("Email and password are required")

        # Check if Kirak is available
        if not hasattr(auth, 'kirak') or auth.kirak is None:
            auth.logger.error(f"[LOGIN] Kirak instance not available")
            raise KirakException("Kirak instance not configured",
                                 code="INTERNAL_ERROR", status_code=500)

        auth.logger.debug("[LOGIN] Fetching user by email via Kirak")

        with as_system():
            fetch_result = await auth.kirak.fetch("users", {"email": email}, limit=1)

        if not fetch_result.get("data"):
            auth.logger.warning("[LOGIN] Failed login attempt for email: %s***%s", email[:3], email[email.find('@'):])
            emit_audit_event(
                "auth.login.failure",
                actor_email=email,
                ip_address=ip_address,
                user_agent=user_agent,
                metadata={"reason": "user_not_found"},
            )
            # Equalise timing with the valid-user / wrong-password path so callers
            # cannot determine whether an email is registered by measuring response time.
            auth_cfg = getattr(getattr(getattr(auth, "kirak", None), "manifest", None), "auth", None)
            try:
                await verify_password(password, await _get_dummy_hash(
                    getattr(auth_cfg, "bcrypt_rounds", DEFAULT_BCRYPT_ROUNDS)))
            except Exception:
                pass
            raise AuthenticationError("Invalid email or password", code="INVALID_CREDENTIALS")

        user = fetch_result["data"][0]

        # Verify password
        stored_hash = str(user.get("password", "")).strip()
        auth.logger.debug("[LOGIN] Attempting authentication for email: %s***", email[:3])

        try:
            password_valid = await verify_password(password, stored_hash)

            if not password_valid:
                auth.logger.warning("[LOGIN] Password verification failed for email: %s***%s", email[:3], email[email.find('@'):])
                emit_audit_event(
                    "auth.login.failure",
                    actor_email=email,
                    ip_address=ip_address,
                    user_agent=user_agent,
                    metadata={"reason": "wrong_password"},
                )
                raise AuthenticationError("Invalid email or password", code="INVALID_CREDENTIALS")
        except KirakException:
            raise
        except Exception as e:
            auth.logger.error(f"[LOGIN] Password verification error: {str(e)}", exc_info=True)
            raise KirakException("Error verifying password",
                                 code="INTERNAL_ERROR", status_code=500)

        # Password verified successfully
        user_id = user["id"]
        auth.logger.debug(f"[LOGIN] User authenticated: {user_id}")

        # Step 2: Fetch full user data via Kirak (without password)
        auth.logger.debug(f"[LOGIN] Fetching user details via Kirak")
        with as_system():
            user_result = await auth.kirak.fetch("users", {
                "id": user_id,
                "deleted_at__is_null": True,
            }, limit=1)

        if user_result.get("statusCode") != 200 or not user_result.get("data"):
            auth.logger.error(f"[LOGIN] Could not fetch user data via Kirak")
            raise KirakException("Failed to fetch user data",
                                 code="INTERNAL_ERROR", status_code=500)

        user_data_from_kirak = user_result["data"][0]

        # Make datetime fields timezone-aware
        user_data_from_kirak['last_login_at'] = make_timezone_aware(user_data_from_kirak.get('last_login_at'))
        user_data_from_kirak['created_at'] = make_timezone_aware(user_data_from_kirak.get('created_at'))

        # Closed or deactivated (use value from direct query, not Kirak); an account its user
        # closed is offered for reopening once MFA has passed too.
        admit_before_mfa(auth, user)

        # Check if email is verified (use value from direct query, not Kirak)
        is_verified_value = user.get("is_verified", False)
        is_verified = is_verified_value in (True, 't', 'true', 'True', 1, '1')
        auth.logger.debug(f"[LOGIN] is_verified raw value: {is_verified_value!r}, parsed: {is_verified}")
        if not is_verified:
            auth.logger.info(f"[LOGIN] Unverified email login for user_id: {user_id}")
            raise KirakException(
                "Please verify your email address before logging in",
                code="EMAIL_NOT_VERIFIED", status_code=403)

        # MFA gate: with a confirmed authenticator, no tokens without a code from one (or a backup code),
        # sent here as mfa_code or to /auth/mfa/challenge with the token MFA_REQUIRED gives.
        try:
            from ..utils import mfa, mfa_challenge
            if await mfa.mfa_enabled(auth.kirak, user_id):
                if not mfa_code:
                    raise mfa_challenge.required(user_id, device_token=device_token)
                await mfa.check_code(auth, user_id, mfa_code)
        except KirakException:
            raise
        except Exception as _mfa_err:
            auth.logger.error("[LOGIN] MFA check failed: %s", _mfa_err, exc_info=True)
            raise KirakException("Authentication error",
                                 code="INTERNAL_ERROR", status_code=500)
        offer_reopen(auth, user, device_token=device_token)

        # Generate access and refresh tokens
        algorithm = auth.config.jwt_algorithm
        expires_seconds = access_token_expire_seconds(auth.config)
        expires_days = auth.config.refresh_token_expire_days
        access_token = generate_access_token(user_data_from_kirak, expires_seconds=expires_seconds, algorithm=algorithm)
        refresh_token = generate_refresh_token(user_data_from_kirak, expires_days=expires_days, algorithm=algorithm)
        access_expires_at = get_current_utc() + timedelta(seconds=expires_seconds)
        refresh_expires_at = get_current_utc() + timedelta(days=expires_days)
        
        access_token_hash = hashlib.sha256(access_token.encode()).hexdigest()
        refresh_token_hash = hashlib.sha256(refresh_token.encode()).hexdigest()

        # Access tokens are not persisted -- only refresh tokens are stored.
        # The JWT itself is the access credential; blacklisting uses the JTI.

        # Create refresh token using Kirak
        auth.logger.debug(f"[LOGIN] Creating refresh token via Kirak")
        with as_system():
            await auth.kirak.create("auth_tokens", {
                "user_id": user_id,
                "token_hash": refresh_token_hash,
                "token_type": "refresh",
                "ip_address": ip_address,
                "user_agent": user_agent,
                "expires_at": refresh_expires_at,
                "family_id": str(uuid.uuid4()),
            })

        # Update user's last login using Kirak
        if device_token != "":
            update_data = {
                "device_token": device_token,
                "last_login_at": get_current_utc()
            }
        else:
            update_data = {
                "last_login_at": get_current_utc()
            }

        auth.logger.debug(f"[LOGIN] Updating user via Kirak")
        with as_system():
            await auth.kirak.update("users", {"id": user_id}, update_data)

        # Prepare response data (exclude sensitive information)
        response_user_data = {
            "user_id": user_data_from_kirak["id"],
            "email": user_data_from_kirak["email"],
            "first_name": user_data_from_kirak.get("first_name"),
            "last_name": user_data_from_kirak.get("last_name"),
            "phone_number": user_data_from_kirak.get("phone_number"),
            "role": user_data_from_kirak.get("role", "user"),
            "is_verified": user_data_from_kirak.get("is_verified", False),
            "created_at": user_data_from_kirak["created_at"].isoformat() if user_data_from_kirak.get("created_at") else None,
            "last_login_at": get_current_utc().isoformat()
        }

        auth.logger.info(f"[LOGIN] Successful login for user_id: {user_id}")
        emit_audit_event(
            "auth.login.success",
            actor_id=str(user_id),
            actor_email=email,
            ip_address=ip_address,
            user_agent=user_agent,
        )
        return create_success_response(
            data={
                "user": response_user_data,
                "accessToken": access_token,
                "refreshToken": refresh_token,
                # Access token expiration in seconds
                "expiresIn": int((access_expires_at - get_current_utc()).total_seconds())
            },
            message="Login successful",
        )

    except ImportError as e:
        auth.logger.error(f"[LOGIN] Missing dependency: {str(e)}", exc_info=True)
        raise KirakException(f"Missing required dependency: {str(e)}",
                             code="INTERNAL_ERROR", status_code=500)

    except (HTTPException, KirakException):
        raise

    except Exception as e:
        auth.logger.error(f"[LOGIN] Unexpected error: {str(e)}", exc_info=True)
        raise KirakException(
            "An unexpected error occurred during login. Please try again.",
            code="INTERNAL_ERROR", status_code=500)
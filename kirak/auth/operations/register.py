# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Register operation - User registration using Kirak queries
"""
import ipaddress
import sys
from typing import Dict, Any, Optional
from urllib.parse import urlsplit

from fastapi import HTTPException
from kirak.core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.redact import payload_shape
from kirak.core.exceptions import ConfigurationError, KirakException, ValidationError

from .generate_verification_link import verification_link_problem
from ..utils.auth_email import VERIFICATION, send_auth_email
from ..utils.sign_up import METHOD_PASSWORD
from ..utils.password import DEFAULT_BCRYPT_ROUNDS, hash_password, validate_password_requirements
from ..utils.datetime import get_current_utc
from ..utils.validation import string_param, text_param, validate_email


def _is_local(base_url: str) -> bool:
    """base_url points at this machine: localhost, *.localhost, or a loopback address."""
    host = (urlsplit(base_url or "").hostname or "").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _print_link_on_local_app(auth, email: str, link: str) -> None:
    """When no verification email could be sent on an app whose base_url is local, print the link to
    the server console so the developer can verify the account and sign in. Not logged: the logs mask
    its token, and they may leave the machine. A link to a local address works only on that machine."""
    if not _is_local(auth.kirak.manifest.base_url):
        return
    print(f"[kirak] No verification email was sent for {email}. Open this link to verify the account "
          f"(shown because base_url is local):\n  {link}", file=sys.stderr, flush=True)


async def _try_verification_link(auth, args: Dict[str, Any]) -> tuple[bool, Dict[str, Any]]:
    """Call generate_verification_link, tolerating both a raised KirakException
    and a returned error dict (some callers stub it). Returns (ok, result)."""
    try:
        result = await auth.generate_verification_link(args)
    except KirakException as exc:
        return False, {"error": exc.code}
    ok = result.get("status") == "success" or bool(result.get("success"))
    return ok, result


async def _register(
    auth,
    model_name: str,
    params: Optional[Dict[str, Any]] = None,
    current_user=None
) -> Dict[str, Any]:
    """
    Register a new user account

    Expected params:
    - email: str (required)
    - password: str (required)
    - first_name: str (optional)
    - last_name: str (optional)

    Returns:
        Canonical success envelope with user data; raises KirakException on failure.
    """
    auth.logger.debug(f"[REGISTER] Initial params {payload_shape(params)}")
    payload = params or {}

    try:
        # Validate required fields
        email = text_param(payload, 'email').lower()
        password = string_param(payload, 'password')
        first_name = text_param(payload, 'first_name')
        last_name = text_param(payload, 'last_name')
        role = 'user'  # self-registration always assigns 'user'; role is never caller-controlled

        auth.logger.debug("[REGISTER] Processing registration for email: %s***", email[:3])

        # Validate email and password
        if not email or not password:
            raise ValidationError("Email and password are required")

        # Validate email format
        is_valid_email, email_error = validate_email(email)
        if not is_valid_email:
            raise ValidationError(email_error)

        # Validate password strength
        auth_manifest = getattr(getattr(auth, "kirak", None), "manifest", None)
        auth_cfg = getattr(auth_manifest, "auth", None)
        is_valid_password, password_error = validate_password_requirements(
            password,
            complexity_enabled=getattr(auth_cfg, "password_complexity", True),
        )
        if not is_valid_password:
            raise KirakException(password_error, code="WEAK_PASSWORD", status_code=400)

        # Check if Kirak is available
        if not hasattr(auth, 'kirak') or auth.kirak is None:
            auth.logger.error(f"[REGISTER] Kirak instance not available")
            raise KirakException("Kirak instance not configured",
                                 code="INTERNAL_ERROR", status_code=500)

        # Without a verification link a new user could never sign in: refuse before creating one.
        problem = verification_link_problem(auth.kirak.manifest.base_url)
        if problem:
            auth.logger.error(f"[REGISTER] Refused: {problem}, so no verification link can be sent")
            raise ConfigurationError(f"Registration is unavailable: {problem}")

        # Check if email already exists using Kirak
        auth.logger.debug("[REGISTER] Checking if email exists: %s***", email[:3])
        try:
            with as_system():
                existing_user = await auth.kirak.exists("users", {
                    "email": email,
                    "deleted_at__is_null": True
                })

            if existing_user.get("data", {}).get("exists"):
                auth.logger.info("[REGISTER] Email already registered: %s***%s", email[:3], email[email.find('@'):])
                raise KirakException("Email is already registered",
                                     code="EMAIL_ALREADY_EXISTS", status_code=409)
        except KirakException as e:
            if e.code == "EMAIL_ALREADY_EXISTS":
                raise
            # Probe failed (e.g. model has no 'exists' policy) - fall through to
            # creation and let the unique constraint catch a real duplicate.
            auth.logger.warning(f"[REGISTER] Email-exists probe failed ({e.code}); deferring to create")
        except Exception as e:
            auth.logger.error(f"[REGISTER] Error checking existing email: {str(e)}", exc_info=True)
            # Continue to creation - let Kirak handle duplicate detection

        # Hash password using bcrypt
        auth.logger.debug(f"[REGISTER] Hashing password")
        hashed_password = await hash_password(
            password,
            rounds=getattr(auth_cfg, "bcrypt_rounds", DEFAULT_BCRYPT_ROUNDS),
        )

        # Create user using Kirak
        auth.logger.debug(f"[REGISTER] Creating user via Kirak")
        try:
            with as_system():  # only system writes the password field
                user_result = await auth.kirak.create("users", {
                    "email": email,
                    "password": hashed_password,
                    "first_name": first_name or None,
                    "last_name": last_name or None,
                    "role": role,
                    "is_active": True,
                    "is_verified": False,
                })

            auth.logger.debug(f"[REGISTER] Kirak create user result: {user_result}")

            # Handle non-200 status codes from Kirak
            if user_result.get("statusCode") != 200:
                auth.logger.error(f"[REGISTER] Failed to create user: {user_result.get('message')}")

                error_message = user_result.get("message", "Failed to create user")
                status_code = user_result.get("statusCode", 500)

                # Check if it's a duplicate email error
                if "already exists" in error_message.lower() or status_code == 403:
                    raise KirakException("Email is already registered",
                                         code="EMAIL_ALREADY_EXISTS", status_code=409)

                raise KirakException(error_message, code="INTERNAL_ERROR", status_code=500)

        except KirakException:
            raise
        except Exception as kirak_error:
            auth.logger.error("[REGISTER] Kirak create exception: %s", kirak_error, exc_info=True)
            raise KirakException("Failed to create user account",
                                 code="INTERNAL_ERROR", status_code=500)

        user_id = user_result["data"]["id"]
        auth.logger.info("[REGISTER] User registered successfully: %s", user_id)

        base_user = {
            "user_id": user_id,
            "email": email,
            "first_name": first_name or None,
            "last_name": last_name or None,
            "role": role,
            "is_active": True,
            "is_verified": False,
            "created_at": get_current_utc().isoformat(),
        }

        # Generate verification link (routed through dispatch so hooks fire)
        vr_ok, verification_result = await _try_verification_link(auth, {
            "user_id": user_id,
            "email": email,
            "type": "email_verification"
        })

        if not vr_ok:
            auth.logger.error(f"[REGISTER] Failed to generate verification link: {verification_result.get('error')}")
            return create_success_response(
                data={"user": base_user, "method": METHOD_PASSWORD, "verification_email_sent": False},
                message="Registration successful. Verification email could not be sent.",
            )

        auth.logger.info(f"[REGISTER] Generated verification link: {verification_result}")
        verification_link = verification_result["data"]["secure_link"]
        try:
            await send_auth_email(auth, VERIFICATION, email, {"verification_link": verification_link})
        except KirakException as e:
            auth.logger.error(f"[REGISTER] Verification email not sent: {e.message} ({e.code})")
            _print_link_on_local_app(auth, email, verification_link)
            return create_success_response(
                data={"user": base_user, "method": METHOD_PASSWORD, "verification_email_sent": False},
                message="Registration successful. Verification email could not be sent.",
            )

        verification_email_sent = True
        return create_success_response(
            data={
                "user": base_user,
                "method": METHOD_PASSWORD,
                "verification_email_sent": verification_email_sent,
            },
            message="Registration successful. Please check your email for verification instructions.",
        )

    except ImportError as e:
        auth.logger.error(f"[REGISTER] Missing dependency: {str(e)}", exc_info=True)
        raise KirakException(f"Missing required dependency: {str(e)}",
                             code="INTERNAL_ERROR", status_code=500)

    except (HTTPException, KirakException):
        raise

    except Exception as e:
        auth.logger.error(f"[REGISTER] Unexpected error: {str(e)}", exc_info=True)
        raise KirakException(
            "An unexpected error occurred during registration. Please try again.",
            code="INTERNAL_ERROR", status_code=500)

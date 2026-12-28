# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""JWT token utility functions."""

import logging
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Dict, Any, Optional

from kirak.core.access_levels import SYSTEM_ROLE
from kirak.core.exceptions import PermissionDenied

try:
    import jwt
    JWT_AVAILABLE = True
except ImportError:
    JWT_AVAILABLE = False

# Allowlist of accepted HMAC algorithms.  "none" and asymmetric algorithms are
# excluded to prevent algorithm-confusion / unsigned-token attacks.
_ALLOWED_ALGORITHMS = {"HS256", "HS384", "HS512"}

# "system" is Kirak's own internal role (it bypasses field-level security): it comes only from
# Kirak's code (as_system()), never from a credential, even if users.role holds it.
RESERVED_ROLE_SIGN_IN = f"Accounts with the reserved role '{SYSTEM_ROLE}' cannot sign in."
RESERVED_ROLE_TOKEN = f"A credential cannot carry the reserved role '{SYSTEM_ROLE}'."

_logger = logging.getLogger(__name__)
_refresh_secret_warned = False


_DEFAULT_ACCESS_TOKEN_MINUTES = 15


def access_token_expire_seconds(config: Any) -> int:
    """Access token lifetime from the auth config: access_token_expire_minutes when set, else
    access_token_expire_hours when set, else 15 minutes."""
    minutes = getattr(config, "access_token_expire_minutes", None)
    if minutes:
        return int(minutes) * 60
    hours = getattr(config, "access_token_expire_hours", None)
    if hours:
        return int(hours) * 3600
    return _DEFAULT_ACCESS_TOKEN_MINUTES * 60


def now_in_milliseconds() -> float:
    """The current time in seconds, cut to the millisecond. An access token's iat and a
    revocation (token_revocation) use it, so a token issued after a revocation in the same
    second is told apart from one issued before it. Cut, not rounded: an earlier event never
    gets the later time."""
    return int(time.time() * 1000) / 1000


def generate_access_token(
    user: Dict[str, Any],
    expires_seconds: int = 3600,
    algorithm: str = "HS256",
) -> str:
    """
    Generate JWT access token.

    Args:
        user: User dictionary containing id, email, and role.
        expires_seconds: Token lifetime in seconds; callers pass access_token_expire_seconds(auth.config).
        algorithm: HMAC algorithm (HS256/HS384/HS512). Read from auth.config by callers.

    Returns:
        JWT token string.
    """
    if not JWT_AVAILABLE:
        raise ImportError("PyJWT library not installed. Install with: pip install PyJWT")

    if algorithm not in _ALLOWED_ALGORITHMS:
        raise ValueError(
            f"Unsupported JWT algorithm '{algorithm}'. "
            f"Allowed values: {', '.join(sorted(_ALLOWED_ALGORITHMS))}"
        )

    secret_key = os.getenv("KIRAK_AUTH_JWT_SECRET_KEY")
    if not secret_key:
        raise ValueError("KIRAK_AUTH_JWT_SECRET_KEY environment variable is not set")

    if user.get("role") == SYSTEM_ROLE:
        raise PermissionDenied(RESERVED_ROLE_SIGN_IN)

    issued_at = now_in_milliseconds()
    payload = {
        "sub": str(user["id"]),
        "email": user.get("email"),
        "role": user.get("role", "user"),
        "jti": str(uuid.uuid4()),
        "exp": issued_at + expires_seconds,
        "iat": issued_at,
        "type": "access",
    }

    return jwt.encode(payload, secret_key, algorithm=algorithm)


def generate_refresh_token(
    user: Dict[str, Any],
    expires_days: int = 14,
    algorithm: str = "HS256",
) -> str:
    """
    Generate JWT refresh token.

    Args:
        user: User dictionary containing id, email, and role.
        expires_days: Token expiration time in days. Read from auth.config by callers.
        algorithm: HMAC algorithm (HS256/HS384/HS512). Read from auth.config by callers.

    Returns:
        JWT refresh token string.
    """
    if not JWT_AVAILABLE:
        raise ImportError("PyJWT library not installed. Install with: pip install PyJWT")

    if algorithm not in _ALLOWED_ALGORITHMS:
        raise ValueError(
            f"Unsupported JWT algorithm '{algorithm}'. "
            f"Allowed values: {', '.join(sorted(_ALLOWED_ALGORITHMS))}"
        )

    global _refresh_secret_warned
    if not os.getenv("KIRAK_AUTH_JWT_REFRESH_SECRET_KEY") and not _refresh_secret_warned:
        _logger.warning(
            "KIRAK_AUTH_JWT_REFRESH_SECRET_KEY is not set; "
            "refresh tokens share the access token secret. "
            "Set a separate key in production."
        )
        _refresh_secret_warned = True
    secret_key = os.getenv("KIRAK_AUTH_JWT_REFRESH_SECRET_KEY") or os.getenv("KIRAK_AUTH_JWT_SECRET_KEY")
    if not secret_key:
        raise ValueError(
            "KIRAK_AUTH_JWT_SECRET_KEY or KIRAK_AUTH_JWT_REFRESH_SECRET_KEY "
            "environment variable is not set"
        )

    payload = {
        "sub": str(user["id"]),
        "jti": str(uuid.uuid4()),
        "exp": datetime.now(timezone.utc) + timedelta(days=expires_days),
        "iat": datetime.now(timezone.utc),
        "type": "refresh",
    }

    return jwt.encode(payload, secret_key, algorithm=algorithm)


def verify_signature(token: str, token_type: str = "access", audience: Optional[str] = None) -> Dict[str, Any]:
    """
    The payload of a token signed with the current key of its type, or with the previous key
    during a key rotation (KIRAK_AUTH_JWT_OLD_SECRET_KEY, KIRAK_AUTH_JWT_REFRESH_OLD_SECRET_KEY).
    Checks the signature, the expiry and the audience; the caller checks the other claims (type,
    role). A token with an audience is refused unless the caller names it, so an OAuth token
    (kirak/auth/oauth_server) is never taken for a session.

    Raises:
        jwt.ExpiredSignatureError: If the token has expired.
        jwt.InvalidTokenError: If no key verifies it.
    """
    if not JWT_AVAILABLE:
        raise ImportError("PyJWT library not installed")

    if token_type == "refresh":
        secret_key = os.getenv("KIRAK_AUTH_JWT_REFRESH_SECRET_KEY") or os.getenv("KIRAK_AUTH_JWT_SECRET_KEY")
        old_secret_key = (
            os.getenv("KIRAK_AUTH_JWT_REFRESH_OLD_SECRET_KEY")
            or os.getenv("KIRAK_AUTH_JWT_OLD_SECRET_KEY")
        )
    else:
        secret_key = os.getenv("KIRAK_AUTH_JWT_SECRET_KEY")
        old_secret_key = os.getenv("KIRAK_AUTH_JWT_OLD_SECRET_KEY")

    if not secret_key:
        raise ValueError("KIRAK_AUTH_JWT_SECRET_KEY environment variable is not set")

    # Pass the full allowlist -- never a single algorithm string -- so PyJWT
    # cannot be tricked into accepting a token signed with a different algorithm.
    try:
        return jwt.decode(token, secret_key, algorithms=list(_ALLOWED_ALGORITHMS), audience=audience)
    except jwt.ExpiredSignatureError:
        raise
    except jwt.InvalidTokenError:
        if not old_secret_key:
            raise
        # Zero-downtime key rotation: try old secret before rejecting the token.
        return jwt.decode(token, old_secret_key, algorithms=list(_ALLOWED_ALGORITHMS), audience=audience)


def decode_token(token: str, token_type: str = "access") -> Dict[str, Any]:
    """
    Decode and verify JWT token.

    Args:
        token: JWT token string.
        token_type: Type of token ("access" or "refresh").

    Returns:
        Decoded token payload.

    Raises:
        jwt.ExpiredSignatureError: If token has expired.
        jwt.InvalidTokenError: If token is invalid.
    """
    payload = verify_signature(token, token_type)

    if payload.get("type") != token_type:
        raise jwt.InvalidTokenError(
            f"Invalid token type. Expected {token_type}, got {payload.get('type')}"
        )
    if token_type == "access" and payload.get("role") == SYSTEM_ROLE:
        raise jwt.InvalidTokenError(RESERVED_ROLE_TOKEN)

    return payload

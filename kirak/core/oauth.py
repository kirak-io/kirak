# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
OAuth helpers shared by social login and integrations: a signed, expiring `state` and a stateless
PKCE verifier.

State is HMAC-SHA256 signed with a secret and expires after 10 minutes, so it cannot be forged or
kept for long. Callers spend it once themselves (social login uses `use_once`). Integrations add
their own fields through `extra`; a state without `extra` has the same format social login always
used.

State format: <base64url-payload>.<hmac-sha256-hex>

PKCE: a backend that stores its verifier in a session cannot work without one, because Kirak keeps no
session between the start and the callback. The verifier is derived from the state and a key instead,
so both requests compute the same one, and the key keeps it out of reach of anyone who only sees the
state in the authorize URL.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

STATE_TTL_MINUTES = 10
OAUTH_STATE_COOKIE = "kirak_oauth_state"
_PKCE_LABEL = "kirak-pkce-verifier:"


@dataclass
class OAuthStateParams:
    """Decoded OAuth state parameters."""
    csrf_token: str
    platform: str = "unknown"
    flow: str = "login"
    device_token: Optional[str] = None
    redirect_to: Optional[str] = None  # where the callback sends the app a sign-in code
    code_challenge: Optional[str] = None  # PKCE S256 challenge the code exchange must answer
    expires_at: Optional[datetime] = None
    extra: Dict[str, Any] = field(default_factory=dict)  # a caller's own fields, as given to encode


def generate_csrf_token() -> str:
    """Generate a secure random CSRF token."""
    return secrets.token_urlsafe(32)


def _sign(secret: str, payload_b64: str) -> str:
    return hmac.new(secret.encode("utf-8"), payload_b64.encode("utf-8"), hashlib.sha256).hexdigest()


def encode_oauth_state(
    secret: str,
    platform: Optional[str] = None,
    flow: Optional[str] = None,
    device_token: Optional[str] = None,
    csrf_token: Optional[str] = None,
    redirect_to: Optional[str] = None,
    code_challenge: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
    ttl_seconds: Optional[int] = None,
) -> str:
    """Build an HMAC-signed state string that expires after STATE_TTL_MINUTES, or after ttl_seconds."""
    token = csrf_token or generate_csrf_token()
    lifetime = timedelta(seconds=ttl_seconds) if ttl_seconds else timedelta(minutes=STATE_TTL_MINUTES)
    exp = (datetime.now(timezone.utc) + lifetime).timestamp()

    state_data: Dict[str, Any] = {
        "csrf": token,
        "exp": exp,
        "p": platform or "unknown",
        "f": flow or "login",
    }
    if device_token:
        state_data["d"] = device_token
    if redirect_to:
        state_data["r"] = redirect_to
        state_data["c"] = code_challenge
    if extra:
        state_data["x"] = extra

    json_str = json.dumps(state_data, separators=(",", ":"), sort_keys=True)
    payload_b64 = base64.urlsafe_b64encode(json_str.encode()).decode().rstrip("=")
    return f"{payload_b64}.{_sign(secret, payload_b64)}"


def verify_and_decode_oauth_state(state: str, secret: str) -> OAuthStateParams:
    """Verify the signature and expiry of a state string, then return its decoded parameters.

    Raises ValueError for a missing state, a wrong format, an invalid signature, or an expired state.
    """
    if not state:
        raise ValueError("OAuth state parameter is missing")

    try:
        parts = state.split(".")
        if len(parts) != 2:
            raise ValueError("Invalid state format")
        payload_b64, received_sig = parts[0], parts[1]

        # Constant-time comparison prevents timing-based signature oracle attacks
        if not hmac.compare_digest(received_sig, _sign(secret, payload_b64)):
            raise ValueError("State signature is invalid")

        padded = payload_b64 + "=" * (-len(payload_b64) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))

        if data["exp"] < datetime.now(timezone.utc).timestamp():
            raise ValueError("OAuth state has expired")

        return OAuthStateParams(
            csrf_token=data.get("csrf", ""),
            platform=data.get("p", "unknown"),
            flow=data.get("f", "login"),
            device_token=data.get("d"),
            redirect_to=data.get("r"),
            code_challenge=data.get("c"),
            expires_at=datetime.fromtimestamp(data["exp"], timezone.utc),
            extra=data.get("x") or {},
        )

    except (KeyError, json.JSONDecodeError, UnicodeDecodeError) as e:
        raise ValueError(f"Malformed OAuth state: {e}") from e


def derive_pkce_verifier(key: str, state: str) -> str:
    """The PKCE code_verifier for a state: base64url of an HMAC over the state, without padding."""
    digest = hmac.new(str(key).encode(), f"{_PKCE_LABEL}{state}".encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")

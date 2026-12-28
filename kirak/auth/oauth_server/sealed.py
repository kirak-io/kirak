# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
The two short-lived values of a sign-in, encrypted with KIRAK_AUTH_VERIFICATION_KEY: the request
the sign-in page carries, and the code the client trades for tokens. Nothing is stored until
they are used; then their id is recorded, so each works once.
"""
from __future__ import annotations

import json
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from cryptography.fernet import Fernet, InvalidToken

from kirak.auth.utils.token_blacklist import use_once

REQUEST = "oauth_request"
CODE = "oauth_code"
TTL_SECONDS = {REQUEST: 600, CODE: 60}


def seal(auth: Any, kind: str, payload: Dict[str, Any]) -> str:
    """payload as an encrypted value of this kind, with an id of its own."""
    body = {**payload, "kind": kind, "id": secrets.token_urlsafe(16)}
    return Fernet(auth.config.verification_key).encrypt(json.dumps(body, separators=(",", ":")).encode()).decode()


def unseal(auth: Any, kind: str, value: Any) -> Optional[Dict[str, Any]]:
    """What seal() was given, or None when the value is not one of this kind or is too old."""
    if not isinstance(value, str) or not value:
        return None
    try:
        body = json.loads(Fernet(auth.config.verification_key).decrypt(value.encode(), ttl=TTL_SECONDS[kind]))
    except (InvalidToken, ValueError):
        return None
    return body if isinstance(body, dict) and body.get("kind") == kind else None


async def spend(auth: Any, body: Dict[str, Any]) -> bool:
    """Record an unsealed value as used: True the first time, False after."""
    kind = body["kind"]
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=TTL_SECONDS[kind])
    return await use_once(auth.kirak, f"{kind}:{body['id']}", expires_at)

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Signatures for values Kirak stores and later trusts.

Some stored values are proof of something: "this is the phone's current code", "user 42
enqueued this job", "this API key belongs to an admin". Redis, a queue or a table can be
written by someone who holds its password without holding the app's secrets, so each such
value carries an HMAC made with a key only the app has. A value that does not match is
treated as absent.

    signature(purpose, value) -> hex     verify(purpose, value, mac) -> bool

Each purpose has its own key, derived from KIRAK_AUTH_JWT_SECRET_KEY, so a value signed for
one purpose is never accepted for another, and no new secret is needed. Rotating the JWT
secret invalidates what is in flight (codes, queued jobs, cache entries, paused runs): all
short-lived.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
from typing import Any, Dict, Optional

OTP = "otp"
JOB = "scheduler-job"
SCHEDULE = "scheduler-schedule"
API_KEY_CACHE = "api-key-cache"
APPROVAL = "ai-approval"
MFA_CHALLENGE = "mfa-challenge"
ACCOUNT_REOPEN = "account-reopen"


def _key(purpose: str) -> bytes:
    secret = os.getenv("KIRAK_AUTH_JWT_SECRET_KEY", "")
    return hmac.new(secret.encode("utf-8"), f"kirak:{purpose}".encode("utf-8"), hashlib.sha256).digest()


def canonical(value: Any) -> bytes:
    """One byte form per JSON value: sorted keys, no spaces."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def signature(purpose: str, value: Any) -> str:
    return hmac.new(_key(purpose), canonical(value), hashlib.sha256).hexdigest()


def verify(purpose: str, value: Any, mac: Any) -> bool:
    return isinstance(mac, str) and hmac.compare_digest(mac, signature(purpose, value))


def pack(purpose: str, body: Dict[str, Any]) -> str:
    """A token carrying body, signed for purpose: base64url(body).signature."""
    raw = base64.urlsafe_b64encode(canonical(body)).decode().rstrip("=")
    return f"{raw}.{signature(purpose, body)}"


def unpack(purpose: str, token: Any) -> Optional[Dict[str, Any]]:
    """The body of a token pack() made for purpose; None when it is malformed or altered."""
    raw, _, mac = str(token or "").partition(".")
    try:
        body = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    except (ValueError, binascii.Error):
        return None
    if not isinstance(body, dict) or not verify(purpose, body, mac):
        return None
    return body

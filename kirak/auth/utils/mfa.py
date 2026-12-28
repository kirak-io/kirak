# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
TOTP (Time-based One-Time Password) MFA: a user can have several authenticators.

    auth_mfa               one row per authenticator; it signs in once confirmed_at is set
    auth_mfa_backup_codes  one row per user: SHA-256 hashes of the unused backup codes

MFA is on while the user has a confirmed authenticator. A code is accepted from any confirmed
authenticator, or as a backup code, and only once: an authenticator remembers the last time step
it accepted (last_used_step), and a backup code is removed when used. Both writes are conditional,
so two requests with the same code cannot both pass.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import string
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import pyotp

from kirak.core.context import as_system
from kirak.core.crypto import decrypt, encrypt
from kirak.core.exceptions import AuthenticationError, KirakException
from kirak.core.utils.rate_limit import RateLimiter, RateLimitExceeded

METHODS_MODEL = "auth_mfa"
BACKUP_CODES_MODEL = "auth_mfa_backup_codes"
MAX_METHODS = 5
DEFAULT_METHOD_NAME = "Authenticator"
METHOD_NAME_MAX = 64
# Codes per user without a correct one before MFA_LOCKED, and the window they are counted in.
MAX_FAILURES = 5
FAILURE_WINDOW_SECONDS = 900

_STEP_SECONDS = 30  # RFC 6238 default, what every authenticator app uses
_DRIFT_STEPS = 1  # the code before and after the current one are accepted too
_BACKUP_CODE_CHARS = string.ascii_uppercase + string.digits
_BACKUP_CODE_LENGTH = 10
_BACKUP_CODE_COUNT = 10


def utc_now() -> datetime:
    """Naive UTC, the form the database stores (asyncpg refuses an aware value)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def generate_totp_secret() -> str:
    """Generate a new base32-encoded TOTP secret."""
    return pyotp.random_base32()


def totp_provisioning_uri(secret: str, account: str, issuer: str = "Kirak") -> str:
    """Return the otpauth:// URI for QR-code generation. account is what the app shows under the
    issuer: the user's email, or the app's name when they have none."""
    return pyotp.TOTP(secret).provisioning_uri(name=account, issuer_name=issuer)


def matching_step(secret: str, code: str, last_used_step: int) -> Optional[int]:
    """The time step the code belongs to (the current one or one either side), when that step is
    later than last_used_step; otherwise None, so a used code is refused."""
    if not secret:
        # An empty key gives codes anyone can compute.
        return None
    if not code.isascii():
        return None  # compare_digest refuses non-ASCII text; no TOTP code is
    totp = pyotp.TOTP(secret)
    now = int(time.time()) // _STEP_SECONDS
    for step in range(now - _DRIFT_STEPS, now + _DRIFT_STEPS + 1):
        if step > last_used_step and hmac.compare_digest(totp.at(step * _STEP_SECONDS), code):
            return step
    return None


def generate_backup_codes() -> Tuple[List[str], List[str]]:
    """
    Generate 10 single-use backup codes.

    Returns:
        (plaintext_codes, hashed_codes)
        plaintext_codes -- show these to the user ONCE and do not store them
        hashed_codes    -- store these in the database (JSON-serialise before storing)
    """
    plaintext: List[str] = [
        "".join(secrets.choice(_BACKUP_CODE_CHARS) for _ in range(_BACKUP_CODE_LENGTH))
        for _ in range(_BACKUP_CODE_COUNT)
    ]
    hashed = [hashlib.sha256(code.encode()).hexdigest() for code in plaintext]
    return plaintext, hashed


def _encrypt_totp_secret(secret: str, user_id: str) -> str:
    return encrypt({"s": secret}, aad=str(user_id))


def _decrypt_totp_secret(ciphertext: str, user_id: str) -> str:
    if not ciphertext:
        # Cleared by a key rotation (it no longer decrypted): "" accepts no TOTP code, so the
        # user signs in with another authenticator or a backup code.
        return ""
    secret = decrypt(ciphertext, aad=str(user_id)).get("s", "")
    if not secret:
        # A failed decrypt must not become an empty secret that accepts codes.
        raise KirakException(
            "The MFA secret cannot be decrypted; the encryption key may have changed.",
            code="ENCRYPTION_KEY_UNKNOWN", status_code=500)
    return secret


def verify_backup_code(
    code: str, stored_hashes_json: str
) -> Tuple[bool, str]:
    """
    Verify a backup code and return the updated hashes list.

    Returns:
        (is_valid, updated_hashes_json)
        If is_valid is True the matched hash has been removed from the list.
    """
    try:
        stored: List[str] = json.loads(stored_hashes_json)
    except (json.JSONDecodeError, TypeError):
        return False, stored_hashes_json

    code_hash = hashlib.sha256(code.strip().upper().encode()).hexdigest()
    if code_hash in stored:
        stored.remove(code_hash)
        return True, json.dumps(stored)
    return False, stored_hashes_json


# ---------------------------------------------------------------------------
# Stored authenticators and backup codes
# ---------------------------------------------------------------------------

async def _fetch(kirak: Any, model: str, filters: Dict[str, Any]) -> List[Dict[str, Any]]:
    with as_system():
        return (await kirak.fetch(model, filters, limit=100)).get("data") or []


async def _update(kirak: Any, model: str, where: Dict[str, Any], data: Dict[str, Any]) -> bool:
    """One conditional write; False when the row changed since it was read."""
    with as_system():
        result = await kirak.update(model, where, data)
    return int((result.get("data") or {}).get("updated_count") or 0) == 1


async def methods(kirak: Any, user_id: Any) -> List[Dict[str, Any]]:
    """The user's confirmed authenticators: the ones that sign in."""
    return await _fetch(kirak, METHODS_MODEL, {"user_id": user_id, "confirmed_at__is_not_null": True})


async def pending_methods(kirak: Any, user_id: Any) -> List[Dict[str, Any]]:
    """Authenticators set up but not confirmed with a first code."""
    return await _fetch(kirak, METHODS_MODEL, {"user_id": user_id, "confirmed_at__is_null": True})


async def mfa_enabled(kirak: Any, user_id: Any) -> bool:
    return bool(await methods(kirak, user_id))


async def backup_codes_remaining(kirak: Any, user_id: Any) -> int:
    rows = await _fetch(kirak, BACKUP_CODES_MODEL, {"user_id": user_id})
    return len(json.loads(rows[0]["codes"])) if rows else 0


async def replace_backup_codes(kirak: Any, user_id: Any) -> List[str]:
    """A new set of backup codes; the old set stops working. Returns the codes to show once."""
    plaintext, hashed = generate_backup_codes()
    with as_system():
        await kirak.upsert(BACKUP_CODES_MODEL, {"user_id": user_id}, {"codes": json.dumps(hashed)})
    return plaintext


async def turn_off(kirak: Any, user_id: Any) -> None:
    """Remove every authenticator and the backup codes: MFA is off."""
    with as_system():
        await kirak.destroy(METHODS_MODEL, {"user_id": user_id})
        await kirak.destroy(BACKUP_CODES_MODEL, {"user_id": user_id})


async def claim_step(kirak: Any, method: Dict[str, Any], step: int, data: Optional[Dict[str, Any]] = None) -> bool:
    """Record the step as used. False when another request used this authenticator first."""
    return await _update(kirak, METHODS_MODEL,
                         {"id": method["id"], "last_used_step": method.get("last_used_step") or 0},
                         {"last_used_step": step, "last_used_at": utc_now(), **(data or {})})


async def _use_backup_code(kirak: Any, user_id: Any, code: str) -> bool:
    rows = await _fetch(kirak, BACKUP_CODES_MODEL, {"user_id": user_id})
    if not rows:
        return False
    valid, remaining = verify_backup_code(code, rows[0]["codes"])
    if not valid:
        return False
    return await _update(kirak, BACKUP_CODES_MODEL, {"user_id": user_id, "codes": rows[0]["codes"]},
                         {"codes": remaining})


def _attempt_counter(auth: Any) -> Any:
    """The per-user code counter: Redis when configured, else the database."""
    if os.getenv("KIRAK_REDIS_URL", "").strip():
        from kirak.core.utils.redis_rate_limit import RedisRateLimiter
        return RedisRateLimiter(MAX_FAILURES, FAILURE_WINDOW_SECONDS)
    db = getattr(getattr(auth, "kirak", None), "db", None)
    if db is None:
        raise RuntimeError("no database or Redis to count MFA codes in")
    return RateLimiter(db, MAX_FAILURES, FAILURE_WINDOW_SECONDS)


def _counter_unavailable(auth: Any, exc: Exception) -> KirakException:
    auth.logger.error("Could not count an MFA code; refusing it: %s", exc)
    return KirakException("Could not check the MFA code. Please try again.",
                          code="AUTH_UNAVAILABLE", status_code=503)


async def count_attempt(auth: Any, user_id: Any) -> None:
    """Count a code BEFORE it is checked, so a locked user's code is never checked, and
    concurrent guesses cannot all pass a check-then-count gap. Per user, whatever the IP, which
    stops distributed guessing. Fails closed: no counter, no check."""
    try:
        await _attempt_counter(auth).check(f"mfa:fail:user:{user_id}")
    except RateLimitExceeded:
        raise AuthenticationError("Too many failed MFA attempts. Try again in 15 minutes.",
                                  code="MFA_LOCKED") from None
    except Exception as exc:
        raise _counter_unavailable(auth, exc) from None


async def clear_attempts(auth: Any, user_id: Any) -> None:
    """A correct code: the codes counted before it were the user's own typos."""
    try:
        await _attempt_counter(auth).reset(f"mfa:fail:user:{user_id}")
    except Exception as exc:
        # The code was correct and is already used up; the stale count only expires later.
        auth.logger.warning("Could not clear the MFA code count: %s", exc)


async def check_code(auth: Any, user_id: Any, code: str) -> str:
    """Accept a code from any confirmed authenticator, or an unused backup code, once. Returns
    "totp" or "backup". Raises INVALID_MFA_CODE, MFA_LOCKED after MAX_FAILURES codes without a
    correct one (checked before the code), or AUTH_UNAVAILABLE when the counter fails."""
    kirak = auth.kirak
    code = str(code or "").strip()
    await count_attempt(auth, user_id)
    used = await _match_code(kirak, user_id, code)
    if used is None:
        raise AuthenticationError("Invalid MFA code", code="INVALID_MFA_CODE")
    await clear_attempts(auth, user_id)
    return used


async def _match_code(kirak: Any, user_id: Any, code: str) -> Optional[str]:
    for method in await methods(kirak, user_id):
        secret = _decrypt_totp_secret(method.get("totp_secret") or "", user_id)
        step = matching_step(secret, code, method.get("last_used_step") or 0)
        if step is not None and await claim_step(kirak, method, step):
            return "totp"
    if await _use_backup_code(kirak, user_id, code):
        return "backup"
    return None


def caller_id(payload: Dict[str, Any], current_user: Optional[Dict[str, Any]]) -> Tuple[Dict[str, Any], Any]:
    """The caller and their user id. The router passes the JWT caller as _kirak_caller; direct calls
    from app code use current_user."""
    caller = payload.get("_kirak_caller") or current_user
    if not caller:
        raise AuthenticationError("Authentication required")
    user_id = caller.get("id") or caller.get("user_id")
    if not user_id:
        raise AuthenticationError("Cannot determine user identity")
    return caller, user_id

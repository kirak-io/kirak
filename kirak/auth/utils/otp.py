# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
One-time codes a user types in, sent by SMS or email. Kept in Redis when KIRAK_REDIS_URL is
set, else in the auth_codes table.

    issue_code(auth, channel, destination, purpose, user_id=None, label=None)
        makes a code, stores it and sends it; it replaces the live code of the same
        destination, purpose and user
    consume_code(auth, channel, destination, code, purpose, user_id=None)
        True once for the right code

A code belongs to its destination, purpose and user together: a sign-in code cannot add a phone
to an account, and one user's code is not another's. Each guess counts against the code before
it is compared, so parallel guesses cannot get more than MAX_ATTEMPTS, and a right code is
marked used with one conditional write, so it passes once. At most MAX_SENDS_PER_HOUR codes go
to one destination an hour.
"""
import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple

from kirak.core.context import as_system
from kirak.core.exceptions import KirakException, ValidationError
from kirak.core.utils import signing
from kirak.core.utils.rate_limit import RateLimiter, RateLimitExceeded

from .auth_email import OTP_CODE, auth_email_available, send_auth_email
from .sign_up import METHOD_EMAIL_CODE, METHOD_PHONE, after_sign_up, before_sign_up
from .validation import phone_param, text_param, validate_email

MODEL = "auth_codes"

CHANNEL_SMS = "sms"
CHANNEL_EMAIL = "email"
CHANNELS = (CHANNEL_SMS, CHANNEL_EMAIL)

PURPOSE_SIGN_IN = "sign_in"
PURPOSE_LINK_PHONE = "link_phone"
PURPOSE_VERIFY_EMAIL = "verify_email"
PURPOSE_STEP_UP = "step_up"
CORE_PURPOSES = (PURPOSE_SIGN_IN, PURPOSE_LINK_PHONE, PURPOSE_VERIFY_EMAIL, PURPOSE_STEP_UP)
# The app's own purposes start with this, so they never collide with Core's
APP_PURPOSE_PREFIX = "app:"
PURPOSE_MAX_LENGTH = 64

# What the message says the code is for; an app purpose without a label gets the step-up one
_LABELS = {
    PURPOSE_SIGN_IN: "sign in",
    PURPOSE_LINK_PHONE: "add this phone number to your account",
    PURPOSE_VERIFY_EMAIL: "verify your email address",
    PURPOSE_STEP_UP: "confirm it is you",
}

CODE_DIGITS = 6
CODE_LIFETIME_MINUTES = 10
MAX_ATTEMPTS = 5
MAX_SENDS_PER_HOUR = 5
SEND_WINDOW_SECONDS = 3600
# A guess that keeps losing the attempts write to other guesses is refused, never compared
_CLAIM_RETRIES = 3
TOO_MANY_CODES = "OTP_TOO_MANY_CODES"
SIGN_IN_DISABLED = "CODE_SIGN_IN_DISABLED"


def generate_otp(length: int = CODE_DIGITS) -> str:
    """Generate a cryptographically secure random numeric OTP."""
    return ''.join([str(secrets.randbelow(10)) for _ in range(length)])


def hash_otp(otp: str, store_key: str) -> str:
    """What is stored for a code: an HMAC of the code and where it belongs (destination,
    purpose and user), keyed with the app's secret. Someone who can write Redis or
    auth_codes cannot store a code they know, nor recover one by trying all 10**6 codes, and a
    stored value cannot be moved to another destination, purpose or user."""
    return signing.signature(signing.OTP, [store_key, otp])


def get_otp_expiry(minutes: int = CODE_LIFETIME_MINUTES) -> datetime:
    """Get OTP expiration timestamp"""
    return datetime.now(timezone.utc) + timedelta(minutes=minutes)


def _store_key(destination: str, purpose: str, user_id: Optional[Any]) -> str:
    return f"{purpose}:{user_id or '-'}:{destination}"


def check_purpose(purpose: str) -> None:
    """A Core purpose, or the app's own app:<name>; anything else is a 400."""
    if purpose in CORE_PURPOSES:
        return
    if (isinstance(purpose, str) and purpose.startswith(APP_PURPOSE_PREFIX)
            and len(APP_PURPOSE_PREFIX) < len(purpose) <= PURPOSE_MAX_LENGTH):
        return
    raise ValidationError(f"purpose must be one of {', '.join(CORE_PURPOSES)} or "
                          f"{APP_PURPOSE_PREFIX}<name> (at most {PURPOSE_MAX_LENGTH} characters)")


def normalized_destination(channel: str, destination: str) -> str:
    """The destination in the form codes are kept under: E.164 for sms, lower case for email."""
    if channel == CHANNEL_SMS:
        phone = phone_param({"destination": destination}, "destination")
        if not phone:
            raise ValidationError("destination is required")
        return phone
    if channel == CHANNEL_EMAIL:
        email = text_param({"destination": destination}, "destination").lower()
        valid, error = validate_email(email)
        if not valid:
            raise ValidationError(error)
        return email
    raise ValidationError(f"channel must be one of {', '.join(CHANNELS)}")


def sign_in_destination(payload: Dict[str, Any]) -> Tuple[str, str]:
    """(channel, destination) of a sign-in request: phone_number (sms) or email, not both."""
    phone = phone_param(payload)
    email = text_param(payload, "email")
    if phone and email:
        raise ValidationError("Send phone_number or email, not both")
    if phone:
        return CHANNEL_SMS, phone
    if email:
        return CHANNEL_EMAIL, normalized_destination(CHANNEL_EMAIL, email)
    raise ValidationError("phone_number or email is required")


def require_sign_in_channel(auth: Any, channel: str) -> None:
    """403 CODE_SIGN_IN_DISABLED unless kirak.json auth.code_sign_in lists the channel."""
    manifest = getattr(getattr(auth, "kirak", None), "manifest", None)
    manifest_auth = getattr(manifest, "auth", None)
    allowed = getattr(manifest_auth, "code_sign_in", [CHANNEL_SMS])
    if channel not in allowed:
        raise KirakException(f"Signing in with a code by {channel} is not enabled for this app.",
                             code=SIGN_IN_DISABLED, status_code=403)


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------

def _require_sender(auth: Any, channel: str) -> None:
    if channel == CHANNEL_SMS and auth.notifications is None:
        auth.logger.warning("[OTP] Notifications module not configured -- cannot send an SMS code")
        raise KirakException("SMS notifications are not configured", code="INTERNAL_ERROR", status_code=500)
    if channel == CHANNEL_EMAIL and not auth_email_available(auth):
        raise KirakException("No email provider or email relay is configured", code="EMAIL_NOT_CONFIGURED",
                             status_code=503)


async def _send(auth: Any, channel: str, destination: str, code: str, label: str) -> None:
    if channel == CHANNEL_SMS:
        await auth.notifications.send_sms({
            "to": destination,
            "message": f"Your {auth.kirak.manifest.project_name} code to {label} is: {code}. "
                       f"It expires in {CODE_LIFETIME_MINUTES} minutes.",
        })
        return
    await send_auth_email(auth, OTP_CODE, destination,
                          {"code": code, "label": label, "minutes": CODE_LIFETIME_MINUTES})


def _send_counter(auth: Any) -> Any:
    """The per-destination send counter: Redis when configured, else the database."""
    if os.getenv("KIRAK_REDIS_URL", "").strip():
        from kirak.core.utils.redis_rate_limit import RedisRateLimiter
        return RedisRateLimiter(MAX_SENDS_PER_HOUR, SEND_WINDOW_SECONDS)
    db = getattr(getattr(auth, "kirak", None), "db", None)
    if db is None:
        raise RuntimeError("no database or Redis to count codes in")
    return RateLimiter(db, MAX_SENDS_PER_HOUR, SEND_WINDOW_SECONDS)


async def _count_send(auth: Any, destination: str) -> None:
    """Fails closed: a send that cannot be counted is refused."""
    try:
        await _send_counter(auth).check(f"otp:send:{destination}")
    except RateLimitExceeded:
        raise KirakException("Too many codes were sent. Try again in an hour.", code=TOO_MANY_CODES,
                             status_code=429) from None
    except Exception as exc:
        auth.logger.error("Could not count a code send; refusing it: %s", exc)
        raise KirakException("The code could not be sent. Please try again.", code="AUTH_UNAVAILABLE",
                             status_code=503) from None


# ---------------------------------------------------------------------------
# Storing and checking
# ---------------------------------------------------------------------------

def _owner(user_id: Optional[Any]) -> Dict[str, Any]:
    return {"user_id__is_null": True} if user_id is None else {"user_id": user_id}


async def _store_row(auth: Any, channel: str, destination: str, purpose: str, user_id: Optional[Any],
                     otp_hash: str, expires_at: datetime) -> Any:
    where = {"destination": destination, "purpose": purpose, **_owner(user_id)}
    data = {"channel": channel, "destination": destination, "purpose": purpose, "otp_hash": otp_hash,
            "attempts": 0, "expires_at": expires_at, "used_at": None}
    if user_id is not None:
        data["user_id"] = user_id
    with as_system():
        await auth.kirak.destroy(MODEL, where)
        result = await auth.kirak.create(MODEL, data)
    if result.get("statusCode") != 200:
        raise KirakException("Failed to store the code", code="INTERNAL_ERROR", status_code=500)
    return result["data"]["id"]


async def _update(auth: Any, where: Dict[str, Any], data: Dict[str, Any]) -> bool:
    """One conditional write; False when the row changed since it was read."""
    with as_system():
        result = await auth.kirak.update(MODEL, where, data)
    return int((result.get("data") or {}).get("updated_count") or 0) == 1


async def _take_attempt(auth: Any, destination: str, purpose: str, user_id: Optional[Any]) -> Optional[Dict[str, Any]]:
    """The live code row after this guess took one of its attempts; None when there is no live
    code, it is out of attempts, or the writes kept losing to other guesses."""
    where = {"destination": destination, "purpose": purpose, "used_at__is_null": True,
             "expires_at__gt": datetime.now(timezone.utc), **_owner(user_id)}
    for _ in range(_CLAIM_RETRIES):
        with as_system():
            rows = (await auth.kirak.fetch(MODEL, where, limit=1, order_by="created_at", order="desc")
                    ).get("data") or []
        if not rows or int(rows[0].get("attempts") or 0) >= MAX_ATTEMPTS:
            return None
        row = rows[0]
        attempts = int(row.get("attempts") or 0)
        if await _update(auth, {"id": row["id"], "attempts": attempts}, {"attempts": attempts + 1}):
            return row
    return None


async def _consume_row(auth: Any, destination: str, purpose: str, user_id: Optional[Any], otp_hash: str) -> bool:
    row = await _take_attempt(auth, destination, purpose, user_id)
    if row is None or not hmac.compare_digest(str(row.get("otp_hash") or ""), otp_hash):
        return False
    return await _update(auth, {"id": row["id"], "used_at__is_null": True},
                         {"used_at": datetime.now(timezone.utc)})


async def issue_code(auth: Any, channel: str, destination: str, purpose: str, user_id: Optional[Any] = None,
                     label: Optional[str] = None) -> None:
    """Make a code for the destination, purpose and user, store it and send it. Any live code of
    theirs stops working. label says what the code approves; set it from a fixed table, never
    from what a request sent, so a stolen session cannot word the message. Raises KirakException
    when it cannot be sent (OTP_TOO_MANY_CODES after MAX_SENDS_PER_HOUR an hour)."""
    check_purpose(purpose)
    destination = normalized_destination(channel, destination)
    _require_sender(auth, channel)
    await _count_send(auth, destination)

    from .redis_otp import RedisOtpStore
    code = generate_otp()
    store_key = _store_key(destination, purpose, user_id)
    otp_hash = hash_otp(code, store_key)
    expires_at = get_otp_expiry()
    stored_in_redis = await RedisOtpStore.store(store_key, otp_hash, channel, expires_at)
    row_id = None
    if not stored_in_redis:
        row_id = await _store_row(auth, channel, destination, purpose, user_id, otp_hash, expires_at)

    try:
        await _send(auth, channel, destination, code, label or _LABELS.get(purpose, _LABELS[PURPOSE_STEP_UP]))
    except KirakException:
        # A code nobody received must not stay live.
        if stored_in_redis:
            await RedisOtpStore.forget(store_key)
        else:
            with as_system():
                await auth.kirak.destroy(MODEL, {"id": row_id})
        raise


async def consume_code(auth: Any, channel: str, destination: str, code: str, purpose: str,
                       user_id: Optional[Any] = None) -> bool:
    """True when code is the live code of the destination, purpose and user; it is then used up.
    A wrong code counts against it, and after MAX_ATTEMPTS it stops working."""
    check_purpose(purpose)
    destination = normalized_destination(channel, destination)
    store_key = _store_key(destination, purpose, user_id)
    otp_hash = hash_otp(str(code or "").strip(), store_key)

    from .redis_otp import RedisOtpStore
    if await RedisOtpStore.consume(store_key, otp_hash, MAX_ATTEMPTS):
        return True
    # A code stored while Redis was unreachable is in the table.
    return await _consume_row(auth, destination, purpose, user_id, otp_hash)


# ---------------------------------------------------------------------------
# Sign-in by code
# ---------------------------------------------------------------------------

_SIGN_IN_FIELDS = {CHANNEL_SMS: "phone_number", CHANNEL_EMAIL: "email"}
_SIGN_UP_METHODS = {CHANNEL_SMS: METHOD_PHONE, CHANNEL_EMAIL: METHOD_EMAIL_CODE}


async def verify_and_get_user(auth, channel: str, destination: str, otp: str) -> Tuple[bool, Dict[str, Any], str]:
    """Check a sign-in code and return the account it signs in to (created on first sign-in)."""
    try:
        if not await consume_code(auth, channel, destination, otp, PURPOSE_SIGN_IN):
            return False, {}, "Invalid or expired OTP"

        user_data = await get_or_create_user(auth, channel, destination)
        if not user_data:
            return False, {}, "Failed to get or create user"

        return True, user_data, ""

    except KirakException:
        raise
    except Exception as e:
        auth.logger.error(f"[VERIFY_OTP] Error: {str(e)}")
        return False, {}, "OTP verification failed"


async def _mark_email_verified(auth, user: Dict[str, Any]) -> Dict[str, Any]:
    """The code reached the address, so it is verified."""
    if user.get("is_verified"):
        return user
    with as_system():
        await auth.kirak.update("users", {"id": user["id"]}, {"is_verified": True})
    return {**user, "is_verified": True}


async def get_or_create_user(auth, channel: str, destination: str) -> Dict[str, Any]:
    """The account with this phone number or email, created when there is none."""
    field = _SIGN_IN_FIELDS[channel]
    try:
        with as_system():
            user_result = await auth.kirak.fetch("users", {field: destination, "deleted_at__is_null": True})

        if user_result.get("statusCode") == 200 and user_result.get("data"):
            user = user_result["data"][0]
            return await _mark_email_verified(auth, user) if channel == CHANNEL_EMAIL else user

        method = _SIGN_UP_METHODS[channel]
        await before_sign_up(auth, method, {field: destination})
        data = {field: destination, "is_active": True, "role": "user"}
        if channel == CHANNEL_EMAIL:
            data["is_verified"] = True
        with as_system():
            create_result = await auth.kirak.create("users", data)

        if create_result.get("statusCode") == 200:
            # create answers with the new id only; sign-in returns the user's fields.
            with as_system():
                user_result = await auth.kirak.fetch("users", {"id": create_result["data"]["id"]}, limit=1)
            user = user_result["data"][0]
            await after_sign_up(auth, method, user)
            return user

        raise Exception("Failed to create user")

    except KirakException:
        raise  # REGISTRATION_CLOSED, or a before_register hook's refusal
    except Exception as e:
        auth.logger.error(f"[GET_CREATE_USER] Error: {str(e)}")
        return None

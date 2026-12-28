# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Close an account, and restore one inside its window.

Closing turns sign-in off and ends every stored token (refresh tokens, API keys) at once. An
access token stays valid until it expires unless KIRAK_REDIS_URL is set, which rejects it at once
(utils/token_revocation.py); the data stays until purge_at
(auth.account_close_window), when utils/account_purge.py deletes it. Admin and system may
close any account and restore a closed one; a user closes only their own, after signing in
again (password, or a fresh access token) and with an MFA code when MFA is on. A user who closed
their own account may reopen it by signing in before purge_at (reopen_account, utils/reopen.py).
"""
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from kirak.core.access_levels import ADMIN_ROLES, GUEST_ROLE, SYSTEM_ROLE
from kirak.core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import AuthenticationError, KirakException, PermissionDenied, ValidationError
from kirak.core.utils.serializer import datetime_text
from kirak.monitoring.audit import emit_audit_event

from ..utils.account import CLOSE_WINDOW_IMMEDIATE, DEFAULT_CLOSE_WINDOW, close_window
from ..utils.account_purge import enabled_modules, purge_account
from ..utils.auth_email import ACCOUNT_CLOSED, auth_email_available, send_auth_email
from ..utils.jwt import verify_signature
from ..utils.password import verify_password
from ..utils.connected_apps import end_connected_apps
from ..utils.token_revocation import forget_cached_api_keys

# A user without a password proves it is them with an access token this recent.
REAUTH_MAX_AGE = timedelta(minutes=5)


def _utc_now() -> datetime:
    """Naive UTC, the form the database stores (asyncpg refuses an aware value)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _caller(payload: Dict[str, Any], current_user: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    # The router passes the JWT caller as _kirak_caller; direct calls from app code use current_user.
    return payload.get("_kirak_caller") or current_user or {}


async def _user(auth, user_id: Any) -> Dict[str, Any]:
    with as_system():
        rows = (await auth.kirak.fetch("users", {"id": user_id}, limit=1)).get("data") or []
    if not rows:
        raise KirakException("User not found", code="NOT_FOUND", status_code=404)
    return rows[0]


def _target(payload: Dict[str, Any], caller: Dict[str, Any]) -> Any:
    """The account to act on: user_id for admin and system, the caller's own otherwise."""
    role = caller.get("role", GUEST_ROLE)
    caller_id = caller.get("user_id") or caller.get("id")
    target = payload.get("user_id") or caller_id
    if not target:
        if role == SYSTEM_ROLE:
            raise ValidationError("user_id is required")
        raise AuthenticationError("Authentication required", code="MISSING_TOKEN")
    if str(target) != str(caller_id) and role not in ADMIN_ROLES:
        raise PermissionDenied("Cannot close another user's account")
    return target


async def _check_reauth(auth, user: Dict[str, Any], payload: Dict[str, Any], caller: Dict[str, Any]) -> None:
    """The user closing their own account signs in again: the password when the account has
    one, else an access token issued within REAUTH_MAX_AGE; plus the MFA code when MFA is on."""
    stored_hash = str(user.get("password") or "").strip()
    if stored_hash:
        password = payload.get("password")
        if not isinstance(password, str) or not password:
            raise ValidationError("password is required to close the account")
        if not await verify_password(password, stored_hash):
            raise AuthenticationError("Password is incorrect", code="INVALID_CREDENTIALS")
    elif not _fresh_token(caller.get("token")):
        raise AuthenticationError("Sign in again, then close the account within 5 minutes",
                                  code="REAUTH_REQUIRED")
    await _check_mfa(auth, user["id"], str(payload.get("mfa_code") or "").strip())


def _fresh_token(token: Optional[str]) -> bool:
    if not token:
        return False
    try:
        issued_at = verify_signature(token, "access").get("iat")
    except Exception:
        return False
    if not isinstance(issued_at, (int, float)):
        return False
    age = datetime.now(timezone.utc) - datetime.fromtimestamp(issued_at, timezone.utc)
    return age <= REAUTH_MAX_AGE


async def _check_mfa(auth, user_id: Any, code: str) -> None:
    from ..utils import mfa
    if not await mfa.mfa_enabled(auth.kirak, user_id):
        return
    if not code:
        raise KirakException("The account has MFA: send mfa_code", code="MFA_REQUIRED", status_code=403)
    await mfa.check_code(auth, user_id, code)


async def _notify_closed(auth, user: Dict[str, Any], purge_at: datetime) -> None:
    """Tell the user who closed their account when its data goes, and that signing in before then
    reopens it (auth.account_reopen). The close stands if the email fails or cannot be sent."""
    if not user.get("email") or not auth_email_available(auth):
        return
    try:
        await send_auth_email(auth, ACCOUNT_CLOSED, user["email"], {
            "purge_date": purge_at.strftime("%d %B %Y, %H:%M UTC"),
            "login_url": auth.kirak.manifest.branding.login_url,
            "can_reopen": bool(getattr(auth.config, "account_reopen", True)),
        })
    except KirakException as exc:
        auth.logger.error("[CLOSE_ACCOUNT] Account closed email not sent: %s", exc.message)


async def _close_account(auth, model_name: str, params: Optional[Dict[str, Any]] = None,
                         current_user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    payload = params or {}
    caller = _caller(payload, current_user)
    role = caller.get("role", GUEST_ROLE)
    user_id = _target(payload, caller)
    user = await _user(auth, user_id)
    if user.get("closed_at"):
        raise KirakException("The account is already closed", code="ACCOUNT_ALREADY_CLOSED", status_code=409)

    # Admin and system close an account as an administrative act; a user proves it is them.
    if role not in ADMIN_ROLES or str(user_id) == str(caller.get("user_id")):
        await _check_reauth(auth, user, payload, caller)

    # The window is the app's retention policy (kirak.json); only admin and system override it.
    window_name = payload.get("window")
    if window_name and role not in ADMIN_ROLES:
        raise PermissionDenied("Only an admin or the system can choose the window")
    window_name = str(window_name or getattr(auth.config, "account_close_window", None) or DEFAULT_CLOSE_WINDOW)
    window = close_window(window_name)

    modules = enabled_modules(auth)
    for module in modules:
        with as_system():
            await module.check_account_close(user_id)

    closed_at = _utc_now()
    purge_at = closed_at + window
    with as_system():
        await auth.kirak.update("users", {"id": user_id}, {
            "is_active": False,
            "closed_at": closed_at,
            "purge_at": purge_at,
            "closed_by": str(caller.get("user_id") or caller.get("id") or role),
        })
    await forget_cached_api_keys(auth, user_id)
    with as_system():
        await auth.kirak.destroy("auth_tokens", {"user_id": user_id})
    await end_connected_apps(auth, user_id)

    for module in modules:
        try:
            with as_system():
                await module.account_closed(user_id)
        except Exception:
            # The account is closed already; the module's purge_account runs again at the purge.
            auth.logger.exception("[CLOSE_ACCOUNT] %s could not finish closing user %s", module.slug, user_id)

    emit_audit_event("auth.account_closed", actor_id=str(caller.get("user_id") or role),
                     metadata={"user_id": str(user_id), "window": window_name, "purge_at": datetime_text(purge_at)})

    if window_name != CLOSE_WINDOW_IMMEDIATE and str(user_id) == str(caller.get("user_id")):
        await _notify_closed(auth, user, purge_at)
    purged = False
    if window_name == CLOSE_WINDOW_IMMEDIATE:
        try:
            await purge_account(auth, user_id)
            purged = True
        except Exception:
            # purge_at is now, so the next sweep finishes it.
            auth.logger.exception("[CLOSE_ACCOUNT] Purge of user %s failed; the sweep retries it", user_id)

    return create_success_response(data={
        "user_id": user_id,
        "closed_at": datetime_text(closed_at),
        "purge_at": datetime_text(purge_at),
        "purged": purged,
    }, message="Account closed")


async def _restore_account(auth, model_name: str, params: Optional[Dict[str, Any]] = None,
                           current_user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Admin or system: turn sign-in back on for an account closed less than its window ago.
    Sessions, API keys and integration connections ended at the close stay ended."""
    payload = params or {}
    caller = _caller(payload, current_user)
    role = caller.get("role", GUEST_ROLE)
    if role not in ADMIN_ROLES:
        raise PermissionDenied("Admin role required")
    user_id = payload.get("user_id")
    if not user_id:
        raise ValidationError("user_id is required")
    user = await _user(auth, user_id)
    if not user.get("closed_at"):
        raise KirakException("The account is not closed", code="ACCOUNT_NOT_CLOSED", status_code=409)
    purge_at = user.get("purge_at")
    if isinstance(purge_at, str):
        purge_at = datetime.fromisoformat(purge_at)
    if purge_at is not None and purge_at.replace(tzinfo=None) <= _utc_now():
        raise KirakException("The account's data is being deleted; it cannot be restored",
                             code="ACCOUNT_PURGE_STARTED", status_code=409)

    with as_system():
        await auth.kirak.update("users", {"id": user_id}, {
            "is_active": True,
            "closed_at": None,
            "purge_at": None,
            "closed_by": None,
        })
    emit_audit_event("auth.account_restored", actor_id=str(caller.get("user_id") or role),
                     metadata={"user_id": str(user_id)})
    return create_success_response(data={"user_id": user_id}, message="Account restored")


async def _reopen_account(auth, model_name: str, params: Optional[Dict[str, Any]] = None,
                          current_user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Reopen an account its user closed, with the reopen_token a sign-in answered with, and start
    the session that sign-in would have given. Sessions, API keys and integration connections ended
    at the close stay ended."""
    from . import session
    from ..utils import reopen
    from ..utils.social import record_social_login
    from ..utils.token_blacklist import use_once

    payload = params or {}
    token = str(payload.get("reopen_token") or "").strip()
    if not token:
        raise ValidationError("reopen_token is required")
    claims = reopen.read(token)
    with as_system():
        rows = (await auth.kirak.fetch("users", {"id": claims["u"]}, limit=1)).get("data") or []
    if not rows or not reopen.reopenable(auth, rows[0]):
        raise AuthenticationError("This account can no longer be reopened. Sign in again.", code=reopen.INVALID)
    if not await use_once(auth.kirak, f"account_reopen:{claims['jti']}", reopen.expires_at(claims)):
        raise AuthenticationError("This account was already reopened with this step. Sign in again.",
                                  code=reopen.INVALID)
    user_id = rows[0]["id"]
    with as_system():
        await auth.kirak.update("users", {"id": user_id}, {
            "is_active": True,
            "closed_at": None,
            "purge_at": None,
            "closed_by": None,
        })
        user = (await auth.kirak.fetch("users", {"id": user_id}, limit=1))["data"][0]
    emit_audit_event("auth.account_reopened", actor_id=str(user_id), metadata={"user_id": str(user_id)},
                     ip_address=payload.get("ip_address"), user_agent=payload.get("user_agent"))
    await record_social_login(auth.kirak, user_id, claims.get("device_token"))
    return await session._start_session(auth, user, payload.get("ip_address"), payload.get("user_agent"),
                                             flow=claims.get("flow"), platform=claims.get("platform"),
                                             mfa_passed=True)

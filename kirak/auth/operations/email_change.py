# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Change the signed-in user's email, once a link sent to the new address proves it is theirs.

The address is stored only when the link is opened: an address taken on trust would let anyone put
someone else's email on their own verified account, and that person's next social sign-in, which
links by verified email, would land in it.

    request_email_change   -> link to the new address (users.email unchanged)
    verify_email_change    -> users.email = new address, notice to the old one
"""
import json
import os
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from pathlib import Path
from typing import Any, Dict, Optional

from cryptography.fernet import Fernet, InvalidToken

from kirak.core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import ConfigurationError, KirakException, NotFoundError, ValidationError
from kirak.monitoring.audit import emit_audit_event

from .generate_verification_link import verification_link_problem
from .phone_link import _caller_id
from ..utils.auth_email import EMAIL_CHANGE as EMAIL_CHANGE_KIND, EMAIL_CHANGED, auth_email_available, send_auth_email
from ..utils.validation import text_param, validate_email

EMAIL_CHANGE = "email_change"
# Like a password reset link: whoever holds it takes over the account's email.
LINK_LIFETIME = timedelta(hours=1)
_PAGE_TITLE = "Email Change"

try:
    from fastapi.templating import Jinja2Templates
    _templates = Jinja2Templates(directory=str(Path(__file__).parent.parent / "templates"))
except ImportError:
    _templates = None


def _html_response(request, title: str, message: str, response_type: str, status_code: int = HTTPStatus.OK,
                   **extra):
    """Render an HTML template or fall back to plain HTML when Jinja2 is unavailable. The page is
    for a person; the status is for anything that checks the outcome without reading it."""
    if _templates is not None:
        ctx = {"title": title, "message": message, "type": response_type, **extra}
        return _templates.TemplateResponse(request, "response.html", ctx, status_code=status_code)
    from fastapi.responses import HTMLResponse
    color = "green" if response_type == "success" else "red"
    return HTMLResponse(
        f"<html><body><h2 style='color:{color}'>{title}</h2><p>{message}</p></body></html>",
        status_code=status_code,
    )


async def _user(auth, user_id: Any) -> Optional[Dict[str, Any]]:
    with as_system():
        result = await auth.kirak.fetch("users", {"id": user_id}, limit=1)
    rows = result.get("data") or []
    return rows[0] if rows else None


async def _email_taken(auth, email: str, user_id: Any) -> bool:
    with as_system():
        result = await auth.kirak.fetch("users", {"email": email}, limit=1)
    return any(row["id"] != user_id for row in result.get("data") or [])


def _masked(email: str) -> str:
    """n***@example.com: enough for the owner to recognise, not a full address in the old inbox."""
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}"


async def _request_email_change(auth, model_name: str, params: Dict[str, Any] | None = None,
                                current_user=None) -> Dict[str, Any]:
    """Email a link to new_email that changes the signed-in user's email when opened."""
    payload = params or {}
    user_id = _caller_id(payload, current_user)
    new_email = text_param(payload, "new_email").lower()
    is_valid, error = validate_email(new_email)
    if not is_valid:
        raise ValidationError(error, field="new_email")

    problem = verification_link_problem(auth.kirak.manifest.base_url)
    if problem:
        raise ConfigurationError(f"Email change is unavailable: {problem}")
    if not auth_email_available(auth):
        raise ConfigurationError("Email change is unavailable: no email provider (notifications module) "
                                 "or email relay is configured")

    user = await _user(auth, user_id)
    if user is None:
        raise NotFoundError("User not found")
    if (user.get("email") or "") == new_email:
        raise ValidationError("This is already the account's email", field="new_email")
    if await _email_taken(auth, new_email, user_id):
        raise KirakException("Email is already registered", code="EMAIL_ALREADY_EXISTS", status_code=409)

    token = Fernet(os.environ["KIRAK_AUTH_VERIFICATION_KEY"]).encrypt(json.dumps({
        "user_id": user_id,
        # The link works only while the account still has this email: a later change voids it.
        "email": user.get("email"),
        "new_email": new_email,
        "type": EMAIL_CHANGE,
        "exp": (datetime.now(timezone.utc) + LINK_LIFETIME).timestamp(),
    }).encode()).decode()
    link = f"{auth.kirak.manifest.base_url}{auth.mount_path}/email/verify-change?token={token}"
    await send_auth_email(auth, EMAIL_CHANGE_KIND, new_email, {"verification_link": link})
    return create_success_response(
        data={"new_email": new_email},
        message=f"A verification email was sent to {new_email}. Verify it to update your email.",
    )


async def _verify_email_change(auth, model_name: str, params: Dict[str, Any] | None = None, current_user=None):
    """Store the new email from the link request_email_change sent; answers with an HTML page."""
    payload = params or {}
    token = text_param(payload, "token")
    request = payload.get("request")

    def page(message: str, status: HTTPStatus, kind: str = "error", **extra):
        return _html_response(request, _PAGE_TITLE, message, kind, status, **extra)

    if not token:
        return page("The link has no token", HTTPStatus.BAD_REQUEST)
    try:
        data = json.loads(Fernet(os.environ["KIRAK_AUTH_VERIFICATION_KEY"]).decrypt(token.encode()).decode())
    except (InvalidToken, ValueError):
        return page("This link is invalid", HTTPStatus.BAD_REQUEST)
    if data.get("type") != EMAIL_CHANGE:
        return page("This link is invalid", HTTPStatus.BAD_REQUEST)
    if data["exp"] < datetime.now(timezone.utc).timestamp():
        return page("This link has expired. Request the email change again.", HTTPStatus.BAD_REQUEST)

    user_id, new_email = data["user_id"], data["new_email"]
    user = await _user(auth, user_id)
    if user is None or user.get("email") != data["email"]:
        return page("This link is no longer valid: the account's email has changed since it was sent",
                    HTTPStatus.CONFLICT)
    if await _email_taken(auth, new_email, user_id):
        return page("This email is already used by another account", HTTPStatus.CONFLICT)

    try:
        with as_system():
            await auth.kirak.update("users", {"id": user_id}, {"email": new_email, "is_verified": True})
    except KirakException:
        # Another account took the address between the check and the write (users.email is unique).
        if await _email_taken(auth, new_email, user_id):
            return page("This email is already used by another account", HTTPStatus.CONFLICT)
        raise

    emit_audit_event("auth.email_changed", actor_id=str(user_id),
                     metadata={"old_email": _masked(data["email"]), "new_email": _masked(new_email)})
    await _notify_old_address(auth, data["email"], new_email)
    return page("Your email was changed", HTTPStatus.OK, "success",
                redirect_url=auth.kirak.manifest.branding.login_url, redirect_btn_text="Login")


async def _notify_old_address(auth, old_email: Optional[str], new_email: str) -> None:
    """The old owner's warning when they did not ask for the change. The change stands if it fails."""
    if not old_email or not auth_email_available(auth):
        return
    try:
        await send_auth_email(auth, EMAIL_CHANGED, old_email, {"new_email": _masked(new_email)})
    except KirakException as exc:
        auth.logger.error("[EMAIL_CHANGE] Notice to the old address not sent: %s", exc.message)

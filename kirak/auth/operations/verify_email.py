# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Email verification in two steps, like password reset:

    verification email -> GET  {verify_email_page_url or /auth/verify-email}?token=...   a page, changes nothing
    the page's button  -> POST /auth/verify-email {"token": ...}                         verify_email: marks it verified

Opening the link verifies nothing, so a mail scanner or link prefetcher that follows it does not
verify the account. verify_email runs through dispatch: before_verify_email / after_verify_email fire.
"""
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from cryptography.fernet import Fernet, InvalidToken
from fastapi.templating import Jinja2Templates

from kirak.core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException, ValidationError
from ..utils.validation import text_param

LINK_TYPE = "email_verification"
_templates = Jinja2Templates(directory=str(Path(__file__).parent.parent / "templates"))
_INVALID_MSG = "The verification link is invalid or has expired. Please request a new one."


def _invalid() -> KirakException:
    return KirakException(_INVALID_MSG, code="INVALID_VERIFICATION_TOKEN", status_code=400)


def _token_data(auth: Any, token: str) -> Dict[str, Any]:
    """The verification token's contents; INVALID_VERIFICATION_TOKEN when it does not decrypt,
    is another kind of link (a password reset token uses the same key), or has expired."""
    try:
        data = json.loads(Fernet(auth.config.verification_key).decrypt(token.encode()).decode())
    except (InvalidToken, ValueError, TypeError):
        raise _invalid() from None
    if not isinstance(data, dict) or data.get("type") != LINK_TYPE:
        raise _invalid()
    if float(data.get("exp") or 0) < datetime.now(timezone.utc).timestamp():
        raise _invalid()
    return data


async def _verify_email(auth, model_name: str, params: Optional[Dict[str, Any]] = None, current_user=None):
    """Mark the address of a verification link verified. Expects {"token": ...}."""
    token = text_param(params or {}, "token")
    if not token:
        raise ValidationError("Verification token is required")
    data = _token_data(auth, token)
    with as_system():
        result = await auth.kirak.fetch("users", {
            "id": data.get("user_id"),
            "email": data.get("email"),
            "deleted_at__is_null": True,
        }, limit=1)
    user = (result.get("data") or [None])[0]
    if not user:
        # The account is gone, or its address changed since the link was sent.
        raise _invalid()
    if user.get("is_verified"):
        raise KirakException("This email address is already verified.", code="EMAIL_ALREADY_VERIFIED",
                             status_code=409)
    with as_system():
        await auth.kirak.update("users", {"id": user["id"]}, {"is_verified": True})
    return create_success_response(data={"user_id": user["id"], "email": user["email"], "is_verified": True},
                                   message="Email verified successfully")


async def _verify_email_page(auth, model_name: str, params: Optional[Dict[str, Any]] = None, current_user=None):
    """The page the verification link opens: a button that sends the token to POST verify-email."""
    branding = auth.kirak.manifest.branding
    return _templates.TemplateResponse((params or {}).get("request"), "verify_email.html", {
        "logo": branding.logo,
        "login_url": branding.login_url,
        "auth_path": auth.mount_path,
    })

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
What every sign-up route does around creating an account, whatever the method:

    POST /auth/register            method "password"
    first phone-code sign-in       method "phone"    (utils/otp.get_or_create_user)
    first social sign-in           method "social"   (social/accounts.sign_in)
    first email-code sign-in       method "email_code" (utils/otp.get_or_create_user)

    auth.registration "closed"  -> 403 REGISTRATION_CLOSED, nothing created
    before_register hooks       -> a hook that raises (or an async one that times out) refuses it
    ... the users row is created ...
    after_register hooks        -> {"data": {"user": {...}, "method": ...}}

App code that creates users itself (kirak.create("users"), kirak.auth.register()) is not refused
when registration is closed: only the routes a stranger can reach are.
"""
from __future__ import annotations

from typing import Any, Dict

from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException

REGISTRATION_OPEN = "open"
REGISTRATION_CLOSED = "closed"

METHOD_PASSWORD = "password"
METHOD_PHONE = "phone"
METHOD_SOCIAL = "social"
METHOD_EMAIL_CODE = "email_code"

_USER_FIELDS = ("email", "phone_number", "first_name", "last_name", "role", "is_active", "is_verified",
                "created_at")


def refuse_if_closed(auth: Any) -> None:
    """403 REGISTRATION_CLOSED when kirak.json auth.registration is "closed"."""
    manifest = getattr(getattr(auth, "kirak", None), "manifest", None)
    policy = getattr(getattr(manifest, "auth", None), "registration", REGISTRATION_OPEN)
    if policy == REGISTRATION_CLOSED:
        raise KirakException("New accounts cannot be created here.", code="REGISTRATION_CLOSED",
                             status_code=403)


async def before_sign_up(auth: Any, method: str, details: Dict[str, Any]) -> None:
    """The policy, then the before_register hooks, for a phone or social sign-up. The hooks'
    return value is not used: they can refuse the sign-up, not change the account."""
    refuse_if_closed(auth)
    await auth.run_hooks(auth.model_name, "before_register", {**details, "method": method}, None)


async def after_sign_up(auth: Any, method: str, user: Dict[str, Any]) -> None:
    """The after_register hooks for a phone or social sign-up, with the shape register gives them."""
    data = {"user_id": user["id"], **{name: user.get(name) for name in _USER_FIELDS}}
    if data["created_at"] is not None and not isinstance(data["created_at"], str):
        data["created_at"] = data["created_at"].isoformat()
    await auth.run_hooks(auth.model_name, "after_register",
                         create_success_response(data={"user": data, "method": method},
                                                 message="Registration successful."), None)

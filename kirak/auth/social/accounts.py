# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
The account side of a social sign-in: async, after social-core's provider part.

    SocialIdentity (pipeline.py)
        -> the account linked to (provider, uid)            auth_social
        -> or the account with the provider's email, if that account's email is verified  users
        -> or a new account                                   users
           (auth.registration "closed" refuses it; before_register / after_register hooks run,
           utils/sign_up.py)
           (no email: only when the provider block sets allow_no_email)
           (a first sign-in whose email is private or not verified is refused when the provider
           block sets require_public_email / require_verified_email)
        -> link it (once) and store the encrypted extra_data  auth_social

Two first sign-ins at the same moment both try to create; the unique email of users and the
unique (provider, uid) of auth_social make one of them fail, and that one reads back what the
other created. Without an email only the link is unique, so the loser deletes its own new account.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional, Tuple

from kirak.catalog.specs.auth import SOCIAL_DISPLAY_NAMES
from kirak.core.context import as_system
from kirak.core.exceptions import KirakException

from kirak.core.crypto import decrypt, encrypt, key_id_of
from ..utils.reopen import admit_before_mfa
from ..utils.sign_up import METHOD_SOCIAL, after_sign_up, before_sign_up
from .pipeline import SocialIdentity

_log = logging.getLogger(__name__)


async def sign_in(auth: Any, identity: SocialIdentity) -> Dict[str, Any]:
    """The user row this identity signs in as: linked, linked by email to a verified account, or new."""
    kirak = auth.kirak
    log = getattr(auth, "logger", None) or _log
    link = await _link(kirak, identity.provider, identity.uid)
    user = await _user_by_id(kirak, link["user_id"]) if link else None
    if link and user is None:
        # The linked account is gone; this sign-in is treated as a first one.
        log.warning("[SOCIAL] %s link %s points to a missing user; relinking", identity.provider, link["id"])
        await _destroy_link(kirak, link["id"])
        link = None
    if user is None and not _email(identity) and identity.allow_no_email:
        user, created = await _sign_up_without_email(auth, identity)
        if created:
            await after_sign_up(auth, METHOD_SOCIAL, user)
        return user
    created = False
    if user is None:
        user, created = await _find_or_create_user(auth, identity, log)
    # Before anything is written for the account (a new link, the sign-in time). An account its
    # user closed passes: the session step offers to reopen it (utils/reopen.py).
    admit_before_mfa(auth, user)
    if link is None:
        await _create_link(kirak, user["id"], identity)
    elif identity.extra_data:
        await _update_extra_data(kirak, link, identity.extra_data)
    if created:
        await after_sign_up(auth, METHOD_SOCIAL, user)
    return user


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------

def _email(identity: SocialIdentity) -> str:
    return str(identity.details.get("email") or "").lower()


async def _sign_up_without_email(auth: Any, identity: SocialIdentity) -> Tuple[Dict[str, Any], bool]:
    """A new account with no email: only its (provider, uid) link finds it again. Returns the
    user and whether this sign-in created it."""
    kirak = auth.kirak
    user = await _create_user(auth, "", identity)
    linked_id = await _create_link(kirak, user["id"], identity)
    if linked_id == user["id"]:
        return user, True
    # Another first sign-in of the same person linked its own new account first.
    with as_system():
        await kirak.destroy("users", {"id": user["id"]})
    linked = await _user_by_id(kirak, linked_id)
    if linked is None:
        raise KirakException("Could not read the account linked to this sign-in.", code="SOCIAL_AUTH_FAILED",
                             status_code=500)
    return linked, False


async def _find_or_create_user(auth: Any, identity: SocialIdentity, log: Any) -> Tuple[Dict[str, Any], bool]:
    """The account with the identity's email, or a new one; and whether this sign-in created it."""
    kirak = auth.kirak
    email = _email(identity)
    if not email:
        what = "an empty email" if "email" in identity.details else "no email"
        log.error("[SOCIAL] the provider sent %s -- details keys: %s; set auth.social.%s.allow_no_email to "
                  "create accounts without one", what, list(identity.details.keys()), identity.provider)
        raise KirakException(
            "The provider did not share an email address, so this sign-in cannot find or create an account. "
            "Allow access to your email address and try again.",
            code="SOCIAL_EMAIL_MISSING",
            status_code=401,
        )
    _check_email_requirements(identity)
    existing = await _user_by_email(kirak, email)
    if existing:
        return _linkable(existing, identity), False
    try:
        return await _create_user(auth, email, identity), True
    except KirakException as exc:
        if exc.code == "REGISTRATION_CLOSED":
            raise
        # Another sign-in created the account first (users.email is unique).
        existing = await _user_by_email(kirak, email)
        if existing is None:
            raise
        return _linkable(existing, identity), False


def _check_email_requirements(identity: SocialIdentity) -> None:
    """Refuse a first sign-in whose email the app does not accept. The messages are for the user."""
    if identity.require_public_email and identity.email_private:
        raise KirakException(
            "Your GitHub email address is private. Please make your email public in your GitHub "
            "profile settings, then sign in again.",
            code="SOCIAL_EMAIL_PRIVATE",
            status_code=403,
        )
    if identity.require_verified_email and not identity.email_verified:
        provider = SOCIAL_DISPLAY_NAMES.get(identity.provider, identity.provider)
        raise KirakException(
            f"Your {provider} email address is not verified. Please verify it in your {provider} "
            "settings, then sign in again.",
            code="EMAIL_NOT_VERIFIED",
            status_code=403,
        )


def _linkable(user: Dict[str, Any], identity: SocialIdentity) -> Dict[str, Any]:
    """An existing account is linked only when its own email is verified. The provider's flag
    cannot stand in for it: an account created by an unverified sign-in would otherwise be claimed."""
    if user.get("is_verified") not in (True, 't', 'true', 'True', 1, '1'):
        raise KirakException(
            "An account with this email address already exists, and its email address is not "
            "verified, so this sign-in cannot be linked to it.",
            code="SOCIAL_EMAIL_NOT_VERIFIED",
            status_code=409,
        )
    return user


async def _create_user(auth: Any, email: str, identity: SocialIdentity) -> Dict[str, Any]:
    """A new account: always role "user", verified only when the provider says so."""
    kirak = auth.kirak
    await before_sign_up(auth, METHOD_SOCIAL, {
        "provider": identity.provider, "email": email or None, "email_verified": bool(email) and identity.email_verified,
        "first_name": str(identity.details.get("first_name") or ""),
        "last_name": str(identity.details.get("last_name") or ""),
    })
    data = {
        "first_name": str(identity.details.get("first_name") or ""),
        "last_name": str(identity.details.get("last_name") or ""),
        "role": "user",
        "is_active": True,
        "is_verified": bool(email) and identity.email_verified,
    }
    if email:
        # No email is stored as NULL: users.email is unique, and "" would clash on the second account
        data["email"] = email
    with as_system():
        result = await kirak.create("users", data)
    new_id = (result.get("data") or {}).get("id")
    if not new_id:
        raise KirakException("Could not create the account for this sign-in.", code="SOCIAL_AUTH_FAILED",
                             status_code=500)
    user = await _user_by_id(kirak, new_id)
    if user is None:
        raise KirakException("Could not read the account created for this sign-in.", code="SOCIAL_AUTH_FAILED",
                             status_code=500)
    return user


async def _user_by_id(kirak: Any, user_id: Any) -> Optional[Dict[str, Any]]:
    with as_system():
        result = await kirak.fetch("users", {"id": user_id}, limit=1)
    rows = result.get("data") or []
    return rows[0] if rows else None


async def _user_by_email(kirak: Any, email: str) -> Optional[Dict[str, Any]]:
    with as_system():
        result = await kirak.fetch("users", {"email": email}, limit=1)
    rows = result.get("data") or []
    return rows[0] if rows else None


# ---------------------------------------------------------------------------
# Links (auth_social)
# ---------------------------------------------------------------------------

async def _link(kirak: Any, provider: str, uid: str) -> Optional[Dict[str, Any]]:
    with as_system():
        result = await kirak.fetch("auth_social", {"provider": provider, "uid": uid}, limit=1)
    rows = result.get("data") or []
    return rows[0] if rows else None


async def _create_link(kirak: Any, user_id: Any, identity: SocialIdentity) -> Any:
    """The id of the account the link points to: this one, or the one another sign-in linked first."""
    extra_data = encrypt(identity.extra_data, aad=str(user_id)) if identity.extra_data else ""
    try:
        with as_system():
            await kirak.create("auth_social", {
                "provider": identity.provider,
                "uid": identity.uid,
                "user_id": user_id,
                "extra_data": extra_data,
                "key_id": key_id_of(extra_data),
            })
    except KirakException:
        # Another sign-in linked it first ((provider, uid) is unique).
        link = await _link(kirak, identity.provider, identity.uid)
        if link is None:
            raise
        return link["user_id"]
    return user_id


async def _update_extra_data(kirak: Any, link: Dict[str, Any], extra_data: Dict[str, Any]) -> None:
    """Merge the new tokens into the stored ones, as social-core's set_extra_data does."""
    merged = {**decrypt(link.get("extra_data") or "", aad=str(link["user_id"])), **extra_data}
    token = encrypt(merged, aad=str(link["user_id"]))
    with as_system():
        await kirak.update("auth_social", {"id": link["id"]}, {
            "extra_data": token,
            "key_id": key_id_of(token),
        })


async def _destroy_link(kirak: Any, link_id: Any) -> None:
    with as_system():
        await kirak.destroy("auth_social", {"id": link_id})

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
The end of Kirak's social-core pipeline: who the provider says the user is.

social-core runs only the provider part of a sign-in (code exchange, profile, uid,
auth_allowed); its last step, social_identity, returns a SocialIdentity instead of a dict,
which social-core hands back as the result of the sign-in. The account work (find, link or
create the user) is async Kirak code in accounts.py, so no pipeline step touches the database.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from kirak.core.exceptions import AuthenticationError

_TRUE_VALUES = (True, "true", "True", 1, "1")

# A provider whose own flag for "the email is verified" has another name. A flag called `verified`
# can mean something else elsewhere, so each provider is named.
_VERIFIED_FLAGS = {"discord": "verified"}

# Providers whose user data lists the user's emails, each with `verified` and `visibility`.
# Only the listed entry of the email the user signs in with counts.
_EMAIL_LIST_PROVIDERS = ("github",)


def _listed_email(response: Optional[Dict[str, Any]], backend_name: str) -> Dict[str, Any]:
    """The entry of the provider's email list that is the user's email, or {}."""
    response = response or {}
    email = str(response.get("email") or "").lower()
    if not email or backend_name not in _EMAIL_LIST_PROVIDERS:
        return {}
    for entry in response.get("emails") or []:
        if isinstance(entry, dict) and str(entry.get("email") or "").lower() == email:
            return entry
    return {}


def provider_verified_email(response: Optional[Dict[str, Any]], backend_name: str = "") -> bool:
    """Whether the provider's own data says the email is verified.

    Google and Apple (and other OpenID Connect providers) send email_verified; Google's v2
    API sends verified_email; Discord sends verified; GitHub lists the user's emails, each with
    a verified flag (the user:email scope Kirak always asks for). Providers that send none of
    them (Facebook, ...) count as unverified: social-core warns that linking by an unverified
    email lets anyone who registers that address at the provider take over the account.
    """
    response = response or {}
    listed = _listed_email(response, backend_name)
    if listed:
        return listed.get("verified") in _TRUE_VALUES
    flags = ["email_verified", "verified_email"]
    if backend_name in _VERIFIED_FLAGS:
        flags.append(_VERIFIED_FLAGS[backend_name])
    return any(response.get(flag) in _TRUE_VALUES for flag in flags)


def provider_private_email(response: Optional[Dict[str, Any]], backend_name: str = "") -> bool:
    """Whether the provider says the user keeps this email private (GitHub: visibility "private")."""
    return _listed_email(response, backend_name).get("visibility") == "private"


@dataclass(frozen=True)
class SocialIdentity:
    """The user as the provider vouches for them, after social-core checked the sign-in."""

    provider: str
    uid: str
    details: Dict[str, Any] = field(default_factory=dict)
    extra_data: Dict[str, Any] = field(default_factory=dict)
    email_verified: bool = False
    email_private: bool = False
    # auth.social.<provider>.allow_no_email: a first sign-in without an email creates an account
    allow_no_email: bool = False
    # auth.social.<provider>.require_verified_email / require_public_email: a first sign-in whose
    # email is not verified / is private is refused
    require_verified_email: bool = False
    require_public_email: bool = False


def social_identity(
    backend: Any,
    details: Dict[str, Any],
    uid: Optional[str] = None,
    response: Optional[Dict[str, Any]] = None,
    *args: Any,
    **kwargs: Any,
) -> SocialIdentity:
    """Last pipeline step. Not a dict, so social-core stops here and returns it as is."""
    response = response or {}
    return SocialIdentity(
        provider=backend.name,
        uid=str(uid),
        details=dict(details or {}),
        # What social-core's load_extra_data would store (tokens, expiry, auth_time)
        extra_data=backend.extra_data(None, uid, response, details, kwargs) or {},
        email_verified=provider_verified_email(response, backend.name),
        email_private=provider_private_email(response, backend.name),
        allow_no_email=backend.setting("ALLOW_NO_EMAIL", False) is True,
        require_verified_email=backend.setting("REQUIRE_VERIFIED_EMAIL", False) is True,
        require_public_email=backend.setting("REQUIRE_PUBLIC_EMAIL", False) is True,
    )


def identity_from(result: Any) -> SocialIdentity:
    """The SocialIdentity a provider sign-in returned; anything else means it did not finish."""
    if not isinstance(result, SocialIdentity):
        raise AuthenticationError(
            "Could not retrieve user after social authentication", code="SOCIAL_AUTH_FAILED")
    return result

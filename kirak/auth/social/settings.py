# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Where each social login setting comes from: a kirak.json auth.social key or an environment
variable.

Used by the login strategy (to hand social-core its settings) and by kirak validate and
the catalog (to say which keys a provider accepts).
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from kirak.catalog.specs.auth import SOCIAL_SECRET_SETTINGS

# Apple's social-core settings do not follow the standard convention:
# KEY is the private key identifier (not the client ID), CLIENT is the service
# ID (what every other provider calls client_id), and TEAM is the team ID.
# All other providers are resolved by the generic path in strategy.py.
_MANIFEST_MAP: Dict[str, tuple] = {
    "SOCIAL_AUTH_APPLE_ID_KEY": ("apple-id", "key_id"),
    "SOCIAL_AUTH_APPLE_ID_CLIENT": ("apple-id", "client_id"),
    "SOCIAL_AUTH_APPLE_ID_TEAM": ("apple-id", "team_id"),
}

# Settings a backend cannot start a sign-in without, which its code reads in ways discovery misses
# (class attributes, or a default of None that gives a login URL with "None" in it).
# backend name -> social-core settings; each is a lowercase key in the provider's auth.social block.
REQUIRED_BACKEND_SETTINGS: Dict[str, Tuple[str, ...]] = {
    "auth0": ("DOMAIN",),
    "auth0_openidconnect": ("DOMAIN",),
    "oidc": ("OIDC_ENDPOINT",),
    "cas": ("OIDC_ENDPOINT",),
    "eduid-staging": ("OIDC_ENDPOINT",),
    "ping": ("OIDC_ENDPOINT",),
    "vault": ("OIDC_ENDPOINT",),
    "github-enterprise": ("URL",),
    "github-enterprise-org": ("URL",),
    "github-enterprise-team": ("URL",),
    "mediawiki": ("MEDIAWIKI_URL",),
    "azuread-b2c-oauth2": ("POLICY",),
}


def setting_prefix(backend_name: str) -> str:
    """"auth0" -> "SOCIAL_AUTH_AUTH0_", the prefix social-core gives a backend's settings."""
    return f"SOCIAL_AUTH_{backend_name.upper().replace('-', '_')}_"


def backend_manifest_settings(backend: Any) -> Tuple[Dict[str, str], Tuple[str, ...]]:
    """For a discovered backend: the kirak.json keys its auth.social block accepts besides
    the fixed fields ({lowercase key: social-core setting}), and its settings that are
    secrets (read from the environment as SOCIAL_AUTH_<BACKEND>_<SETTING>)."""
    prefix = setting_prefix(backend.name)
    keys: Dict[str, str] = {}
    secrets = []
    for setting in (*backend.settings_read, *REQUIRED_BACKEND_SETTINGS.get(backend.name, ())):
        if setting in SOCIAL_SECRET_SETTINGS:
            secrets.append(setting)
        elif prefix + setting not in _MANIFEST_MAP:  # e.g. Apple's CLIENT is its client_id
            keys[setting.lower()] = setting
    return keys, tuple(secrets)


def backend_for_block(block: str) -> Optional[Any]:
    """The backend an auth.social block configures; hyphens and underscores are interchangeable."""
    from kirak.auth.social.discovery import social_backends

    wanted = block.replace("_", "-").lower()
    return next((b for name, b in social_backends().items() if name.replace("_", "-").lower() == wanted), None)

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
What an enabled social login needs before it can work, and what is missing.

An OAuth 2, OpenID Connect or OAuth 1 backend needs a client id (auth.social.<provider>.client_id
in kirak.json) and a client secret (SOCIAL_AUTH_<BACKEND>_SECRET in the environment). Apple also
needs the key id and the team id; a few backends need their own URL or domain
(REQUIRED_BACKEND_SETTINGS). Other kinds of backend (OpenID 2, SAML, Telegram, ...) take no
client credentials.

Used by startup and by `kirak validate`, so a provider that is enabled but not configured is
reported instead of redirecting to the provider with client_id=None.
"""
from __future__ import annotations

from typing import Any, List, Mapping, Optional, Tuple

from kirak.auth.social.discovery import SocialBackend
from kirak.auth.social.settings import REQUIRED_BACKEND_SETTINGS, setting_prefix

OAUTH2 = "oauth2"
OPENID_CONNECT = "openid_connect"
OAUTH1 = "oauth1"
CLIENT_PROTOCOLS = (OAUTH2, OPENID_CONNECT, OAUTH1)

SECRET_SETTING = "SECRET"
CLIENT_ID_KEY = "client_id"
# Settings Apple's client secret (a JWT Kirak signs) needs besides the private key:
# social-core setting -> auth.social key.
APPLE_BACKEND = "apple-id"
APPLE_REQUIRED = {"KEY": "key_id", "TEAM": "team_id"}


def required_settings(found: SocialBackend) -> Tuple[str, ...]:
    """The auth.social keys the backend needs in kirak.json; empty when it takes no client credentials."""
    if found.protocol not in CLIENT_PROTOCOLS:
        return ()
    if found.name == APPLE_BACKEND:
        return (CLIENT_ID_KEY, *APPLE_REQUIRED.values())
    own = tuple(setting.lower() for setting in REQUIRED_BACKEND_SETTINGS.get(found.name, ()))
    return (CLIENT_ID_KEY, *own)


def secret_variable(found: SocialBackend) -> Optional[str]:
    """The environment variable holding the client secret, or None when the backend takes none."""
    if found.protocol not in CLIENT_PROTOCOLS:
        return None
    return setting_prefix(found.name) + SECRET_SETTING


def missing_settings(found: SocialBackend, block: Mapping[str, Any]) -> List[str]:
    """The required auth.social keys that are absent or empty in the provider's block."""
    return [key for key in required_settings(found) if _blank(block.get(key))]


def secret_is_missing(found: SocialBackend, environ: Mapping[str, str]) -> bool:
    variable = secret_variable(found)
    return variable is not None and _blank(environ.get(variable))


def credentials_problem(found: SocialBackend, block: Mapping[str, Any], environ: Mapping[str, str]) -> Optional[str]:
    """What is missing for an enabled provider, in one sentence; None when it is configured."""
    keys = [f"auth.social.{found.name}.{key}" for key in missing_settings(found, block)]
    variable = secret_variable(found) if secret_is_missing(found, environ) else None
    steps = []
    if keys:
        steps.append(f"set {', '.join(keys)} in kirak.json")
    if variable:
        steps.append(f"set {variable} in the environment")
    if not steps:
        return None
    return f"Social provider '{found.name}' is enabled but not configured: {' and '.join(steps)}."


def _blank(value: Any) -> bool:
    return value is None or not str(value).strip()

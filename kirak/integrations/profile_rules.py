# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The rules that turn a profile and an instance in kirak.json into the effective configuration, and the
checks that keep a placeholder from sending a token to another host (design: Merging and placeholders)."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from kirak.core.exceptions import ConfigurationError

PLACEHOLDER = re.compile(r"\{(settings|connect|connection)\.([A-Za-z_][A-Za-z0-9_]*)\}")
# The instance's own client_id (never the secret), for a header or a URL path (Twitch's Client-Id).
CLIENT_ID = "{client_id}"
# The instance's client secret, only in api.default_headers (Etsy's x-api-key: <keystring>:<shared secret>).
CLIENT_SECRET = "{client_secret}"
# The time of each request, in api.default_headers (Amazon SP-API's x-amz-date): UTC, ISO 8601 basic format.
REQUEST_TIME = "{request_time}"
REQUEST_TIME_FORMAT = "%Y%m%dT%H%M%SZ"
GRANT_CODE = "authorization_code"
GRANT_CLIENT_CREDENTIALS = "client_credentials"
GRANTS = (GRANT_CODE, GRANT_CLIENT_CREDENTIALS)
# The token response fields a profile may point at when they are not next to the access token.
TOKEN_FIELD_PATHS = ("refresh_token_path", "expires_in_path", "expires_at_path", "scope_path",
                     "refresh_expires_in_path")
DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_PKCE = True
_SCOPE_SPLIT = re.compile(r"[\s,]+")


def placeholders(text: str) -> List[Tuple[str, str]]:
    """(kind, key) for each {settings.x}, {connect.x} or {connection.x} in text."""
    return [(match.group(1), match.group(2)) for match in PLACEHOLDER.finditer(text)]


def fill(text: str, values: Mapping[str, Mapping[str, str]], declared: Mapping[str, Mapping[str, Any]]) -> str:
    """text with every placeholder replaced by its value. A missing value, or one that fails its pattern,
    raises ConfigurationError naming the key: the connect is refused rather than sent elsewhere."""
    def replace(match: re.Match) -> str:
        kind, key = match.group(1), match.group(2)
        value = (values.get(kind) or {}).get(key)
        if value is None:
            raise ConfigurationError(f"{kind}.{key} is needed for this URL but has no value", config_key=key)
        pattern = (declared.get(kind) or {}).get(key, {}).get("pattern")
        if pattern and not re.fullmatch(pattern, str(value)):
            raise ConfigurationError(f"{kind}.{key} does not match its pattern", config_key=key)
        return str(value)

    filled = PLACEHOLDER.sub(replace, text)
    if CLIENT_ID in filled:
        client_id = (values.get("client") or {}).get("id")
        if not client_id:
            raise ConfigurationError("{client_id} is used but the instance has no client_id",
                                     config_key="client_id")
        filled = filled.replace(CLIENT_ID, str(client_id))
    return filled


def request_time() -> str:
    """What {request_time} becomes: now, in UTC (20190430T123600Z)."""
    return datetime.now(timezone.utc).strftime(REQUEST_TIME_FORMAT)


def host_allowed(url: str, allowed: Iterable[str]) -> bool:
    """Whether the URL's host is on the list. An entry is a host, or "*.domain" for its subdomains. A bare
    "*" allows nothing."""
    host = (urlsplit(url).hostname or "").lower()
    if not host:
        return False
    for entry in allowed:
        entry = entry.lower()
        if entry.startswith("*."):
            if host.endswith(entry[1:]) and host != entry[2:]:
                return True
        elif entry != "*" and host == entry:
            return True
    return False


def bad_host_entry(entry: str) -> Optional[str]:
    """Why a host entry is refused, or None: a bare "*", or a wildcard that is not a leading "*."."""
    if entry == "*":
        return "a bare * would allow every host"
    if "*" in entry and not (entry.startswith("*.") and "*" not in entry[2:]):
        return "a wildcard is allowed only as a leading '*.' on a domain"
    return None


def _split_scopes(value: Any) -> List[str]:
    if isinstance(value, str):
        return [part for part in _SCOPE_SPLIT.split(value) if part]
    return [str(part) for part in value or [] if str(part)]


def _unique(items: Iterable[str]) -> List[str]:
    seen: Dict[str, None] = {}
    for item in items:
        seen.setdefault(item, None)
    return list(seen)


def merge(profile: Mapping[str, Any], instance: Mapping[str, Any]) -> Dict[str, Any]:
    """The effective configuration of an instance: the profile's facts, with kirak.json's values over them.

    Scopes: a `scope` in kirak.json replaces the profile's default scopes, and the profile's offline scope is
    always added so refresh keeps working. Allowed hosts: kirak.json adds to the profile's list and never
    removes from it. PKCE: kirak.json, then the profile, then true."""
    api = profile.get("api") or {}
    auth = profile.get("auth") or {}
    scopes_facts = profile.get("scopes") or {}

    scopes = _split_scopes(instance["scope"]) if "scope" in instance else _split_scopes(scopes_facts.get("default"))
    offline = scopes_facts.get("offline")
    if offline and offline not in scopes:
        scopes = [*scopes, offline]

    def pick(key: str, default: Any = None) -> Any:
        if key in instance:
            return instance[key]
        if key in auth:
            return auth[key]
        return default

    effective: Dict[str, Any] = {
        "base_url": instance.get("base_url") or api.get("base_url"),
        "allowed_hosts": _unique([*(api.get("allowed_hosts") or []), *(instance.get("allowed_hosts") or [])]),
        "default_headers": dict(api.get("default_headers") or {}),
        "default_params": dict(api.get("default_params") or {}),
        "errors": dict(api.get("errors") or {}),
        "timeout": float(instance.get("timeout") or api.get("timeout") or DEFAULT_TIMEOUT_SECONDS),
        "scopes": scopes,
        "offline_scope": offline,
        "scope_satisfied_by": dict(scopes_facts.get("satisfied_by") or {}),
        "scope_separator": pick("scope_separator", " "),
        "scope_param": pick("scope_param", "scope"),
        "authorize_params": {**(auth.get("authorize_params") or {}), **(instance.get("authorize_params") or {})},
        "authorize_omit": list(auth.get("authorize_omit") or []),
        "redirect_uri": auth.get("redirect_uri"),
        "code_param": auth.get("code_param") or "code",
        "login_hop": dict(auth.get("login_hop") or {}),
        "grants": list(auth.get("grants") or [GRANT_CODE]),
        "token_params": dict(auth.get("token_params") or {}),
        "client_credentials_params": dict(auth.get("client_credentials_params") or {}),
        "client_id_param": auth.get("client_id_param") or "client_id",
        "refresh_params": dict(auth.get("refresh_params") or {}),
        "pkce": instance.get("pkce", auth.get("pkce", DEFAULT_PKCE)),
        "token_auth": pick("token_auth", "basic"),
        "call_with": auth.get("call_with", "access_token"),
        "jwt": dict(auth.get("jwt") or {}),
        "check": auth.get("check", "code"),
        "token_format": pick("token_format", "form"),
        "token_path": pick("token_path", "access_token"),
        "token_fields": {key: auth[key] for key in TOKEN_FIELD_PATHS if auth.get(key)},
        "refresh_lifetime_days": auth.get("refresh_token_lifetime_days"),
        "refresh_rotates": bool(pick("refresh_rotates", False)),
        "expiry_lookup": pick("expiry_lookup"),
        "authorize_url": pick("authorize_url"),
        "token_url": pick("token_url"),
        "refresh_url": pick("refresh_url") or pick("token_url"),
        "revoke_url": pick("revoke_url"),
        "revoke": dict(auth.get("revoke") or {}),
        "pagination": profile.get("pagination"),
        "rate_limit": profile.get("rate_limit"),
        "verify": profile.get("verify"),
        "account": profile.get("account"),
        "sites": profile.get("sites"),
        "limits": profile.get("limits") or {},
        "declared": {kind: profile.get(kind) or {} for kind in ("settings", "connect", "connection")},
        "webhooks": profile.get("webhooks"),
    }
    # api_key placement: kirak.json's "auth" block names where the key goes; the profile gives a default.
    if "auth" in instance:
        effective["key"] = dict(instance["auth"])
    elif auth.get("key") is not None:
        effective["key"] = dict(auth["key"])
    return effective

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""OAuth errors, the MCP servers as OAuth resources, and the rules for redirect URIs."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from kirak.auth.utils.api_key_scopes import MCP_SCOPE_PREFIX

INVALID_REQUEST = "invalid_request"
INVALID_CLIENT = "invalid_client"
INVALID_GRANT = "invalid_grant"
INVALID_TARGET = "invalid_target"
INVALID_REDIRECT_URI = "invalid_redirect_uri"
INVALID_CLIENT_METADATA = "invalid_client_metadata"
ACCESS_DENIED = "access_denied"
UNSUPPORTED_GRANT_TYPE = "unsupported_grant_type"
UNSUPPORTED_RESPONSE_TYPE = "unsupported_response_type"
TEMPORARILY_UNAVAILABLE = "temporarily_unavailable"

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
MAX_URL_LENGTH = 500
_SCHEME = re.compile(r"^[a-z][a-z0-9+.\-]*$")
# Schemes a browser would run, show or send somewhere itself instead of opening an app.
_UNSAFE_SCHEMES = frozenset({"javascript", "data", "vbscript", "file", "blob", "about", "view-source",
                             "ws", "wss", "ftp", "mailto", "tel", "sms"})
_UNSAFE_CHARACTERS = re.compile(r"[\x00-\x20\x7f\\<>\"]")


class OAuthError(Exception):
    """An error in the OAuth wire format: {"error", "error_description"}."""

    def __init__(self, code: str, description: str, status_code: int = 400):
        super().__init__(description)
        self.code = code
        self.description = description
        self.status_code = status_code


@dataclass(frozen=True)
class Resource:
    """One MCP server, as OAuth sees it."""

    name: str
    description: str
    url: str                                              # base_url + /mcp/<name>/: the tokens' audience
    refusal: Callable[[Dict[str, Any]], Optional[str]]    # why this user may not use it, or None

    @property
    def scope(self) -> str:
        return f"{MCP_SCOPE_PREFIX}{self.name}"


def same_resource(requested: str, url: str) -> bool:
    """Whether a client's resource parameter names this URL: the scheme and host in any case, and
    with or without the trailing slash, as clients write both."""
    def canonical(value: str) -> tuple:
        parts = urlsplit(value)
        return parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), parts.query, parts.fragment
    try:
        return canonical(requested) == canonical(url)
    except ValueError:
        return False


def is_loopback_redirect(uri: str) -> bool:
    parts = urlsplit(uri)
    return parts.scheme == "http" and parts.hostname in LOOPBACK_HOSTS


def redirect_uri_problem(uri: Any) -> Optional[str]:
    """Why a client may not be sent back to this URI, or None. https, http on this computer (a
    desktop client listening for the answer), or the scheme of an installed app."""
    if not isinstance(uri, str) or not uri or len(uri) > MAX_URL_LENGTH:
        return f"must be a URL of at most {MAX_URL_LENGTH} characters"
    if _UNSAFE_CHARACTERS.search(uri):
        return "has characters that are not allowed in a URL"
    try:
        parts = urlsplit(uri)
        parts.port  # raises for a port that is not one
    except ValueError:
        return "is not a valid URL"
    if "#" in uri:
        return "must not have a fragment"
    if "*" in uri:
        return "must not have a wildcard"
    if parts.username is not None or parts.password is not None:
        return "must not have a user name or password"
    if parts.scheme == "https":
        return None if parts.hostname else "has no host"
    if parts.scheme == "http":
        return None if parts.hostname in LOOPBACK_HOSTS else "must use https (http only for localhost)"
    if not _SCHEME.match(parts.scheme) or parts.scheme in _UNSAFE_SCHEMES:
        return "has a scheme that is not allowed"
    return None if parts.netloc or parts.path.strip("/") else "names no host or path"


def redirect_uri_matches(requested: str, registered: str) -> bool:
    """Exact, except that a loopback address matches on any port (RFC 8252 section 7.3): a desktop
    client listens on whichever port is free."""
    if requested == registered:
        return True
    if not (is_loopback_redirect(requested) and is_loopback_redirect(registered)):
        return False
    one, other = urlsplit(requested), urlsplit(registered)
    return (one.hostname, one.path, one.query) == (other.hostname, other.path, other.query)


def with_params(uri: str, params: Dict[str, Optional[str]]) -> str:
    """uri with params added to the query it may already have; None values are left out."""
    parts = urlsplit(uri)
    query = parse_qsl(parts.query, keep_blank_values=True) + [(k, v) for k, v in params.items() if v is not None]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))

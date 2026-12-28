# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
The OAuth clients: who asks a user to sign in.

A client_id is one of two things:
  - the id of an auth_oauth_clients row: a client that registered itself (RFC 7591), or one an
    admin added with `kirak mcp oauth-client add`
  - the https URL of the client's metadata document, which Kirak fetches. Its host is who the
    client is, so the consent page can show it as checked; a registered name is only a claim.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import socket
import time
from dataclasses import asdict, dataclass
from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import httpx

from kirak.auth.utils.connected_apps import utc_now
from kirak.core import http
from kirak.core.context import as_system
from kirak.core.utils.ids import parse_uuid

from .protocol import (
    INVALID_CLIENT, INVALID_CLIENT_METADATA, INVALID_REDIRECT_URI, MAX_URL_LENGTH, OAuthError,
    redirect_uri_matches, redirect_uri_problem,
)

CLIENTS_MODEL = "auth_oauth_clients"
SELF_REGISTERED = "self"
ADDED_BY_ADMIN = "admin"
MAX_NAME_LENGTH = 100
MAX_REDIRECT_URIS = 10
UNUSED_CLIENT_LIFETIME = timedelta(days=30)

PUBLIC_CLIENT = "none"  # token_endpoint_auth_method of a client without a secret
DOCUMENT_TIMEOUT_SECONDS = 5.0
MAX_DOCUMENT_BYTES = 64 * 1024
DOCUMENT_CACHE_SECONDS = 3600
MAX_DOCUMENT_CACHE_SECONDS = 86400
MAX_CACHED_DOCUMENTS = 200
_HTTPS_PORT = 443
_MAX_AGE = re.compile(r"max-age=(\d+)")
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff]")

logger = logging.getLogger("kirak.auth.oauth")


@dataclass(frozen=True)
class Client:
    id: str
    name: str
    uri: Optional[str]
    redirect_uris: Tuple[str, ...]
    # The host its metadata document came from; None for a registered client.
    verified_host: Optional[str] = None

    def allows(self, redirect_uri: str) -> bool:
        return any(redirect_uri_matches(redirect_uri, registered) for registered in self.redirect_uris)

    def summary(self) -> Dict[str, Any]:
        """What the sign-in request and the code carry: all but the redirect URIs."""
        fields = asdict(self)
        del fields["redirect_uris"]
        return fields


def _name(value: Any) -> str:
    """A client's name as one line of visible text."""
    return " ".join(_CONTROL_CHARACTERS.sub(" ", value).split())[:MAX_NAME_LENGTH] if isinstance(value, str) else ""


def website_url(value: Any) -> Optional[str]:
    """A client's website, when it is a plain https URL; else none is shown."""
    if not isinstance(value, str) or not value.startswith("https://") or redirect_uri_problem(value):
        return None
    return value


def check_redirect_uris(value: Any) -> List[str]:
    if not isinstance(value, list) or not 0 < len(value) <= MAX_REDIRECT_URIS:
        raise OAuthError(INVALID_REDIRECT_URI, f"redirect_uris must list 1 to {MAX_REDIRECT_URIS} URLs")
    for uri in value:
        problem = redirect_uri_problem(uri)
        if problem:
            raise OAuthError(INVALID_REDIRECT_URI, f"redirect_uri '{uri}' {problem}")
    return list(dict.fromkeys(value))


async def add_client(kirak: Any, name: str, redirect_uris: List[str], uri: Optional[str],
                     registered_by: str) -> str:
    """Store a client; returns its client_id."""
    with as_system():
        result = await kirak.create(CLIENTS_MODEL, {
            "name": name, "uri": uri, "redirect_uris": redirect_uris, "registered_by": registered_by,
        })
    return str(result["data"]["id"])


async def register(kirak: Any, metadata: Any) -> Dict[str, Any]:
    """Dynamic client registration: the client information response. A request for a client
    secret is answered with a public client, as RFC 7591 allows."""
    if not isinstance(metadata, dict):
        raise OAuthError(INVALID_CLIENT_METADATA, "The body must be a JSON object")
    redirect_uris = check_redirect_uris(metadata.get("redirect_uris"))
    name = _name(metadata.get("client_name")) or urlsplit(redirect_uris[0]).hostname or "MCP client"
    uri = website_url(metadata.get("client_uri"))
    await _delete_unused(kirak)
    client_id = await add_client(kirak, name, redirect_uris, uri, SELF_REGISTERED)
    answer = {
        "client_id": client_id,
        "client_id_issued_at": int(time.time()),
        "client_name": name,
        "redirect_uris": redirect_uris,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": PUBLIC_CLIENT,
    }
    return {**answer, "client_uri": uri} if uri else answer


async def _delete_unused(kirak: Any) -> None:
    """Anyone may register, so clients that never got a token do not pile up."""
    with as_system():
        await kirak.destroy(CLIENTS_MODEL, {
            "registered_by": SELF_REGISTERED,
            "last_used_at__is_null": True,
            "created_at__lt": utc_now() - UNUSED_CLIENT_LIFETIME,
        })


async def mark_used(kirak: Any, client_id: str) -> None:
    if parse_uuid(client_id) is None:
        return  # a metadata document: no row
    with as_system():
        await kirak.update(CLIENTS_MODEL, {"id": client_id}, {"last_used_at": utc_now()})


async def _registered(kirak: Any, client_id: str, allow_self_registered: bool) -> Client:
    row_id = parse_uuid(client_id)
    rows = []
    if row_id is not None:
        with as_system():
            rows = (await kirak.fetch(CLIENTS_MODEL, {"id": row_id}, limit=1)).get("data") or []
    if not rows or not (allow_self_registered or rows[0]["registered_by"] == ADDED_BY_ADMIN):
        raise OAuthError(INVALID_CLIENT, "This app is not registered here. Remove the connection in the app and "
                                         "add it again.")
    uris = rows[0]["redirect_uris"]
    return Client(id=row_id, name=rows[0]["name"], uri=rows[0].get("uri"),
                  redirect_uris=tuple(json.loads(uris) if isinstance(uris, str) else uris))


class ClientDirectory:
    """Finds the client a client_id names."""

    def __init__(self, kirak: Any, open_registration: bool):
        self._kirak = kirak
        self.open_registration = open_registration
        # URL -> (client, monotonic time it must be fetched again)
        self._documents: Dict[str, Tuple[Client, float]] = {}

    async def find(self, client_id: str) -> Client:
        if not client_id.startswith("https://"):
            return await _registered(self._kirak, client_id, self.open_registration)
        if not self.open_registration:
            raise OAuthError(INVALID_CLIENT, "Client metadata documents are not accepted here")
        return await self._from_document(client_id)

    async def _from_document(self, url: str) -> Client:
        cached = self._documents.get(url)
        if cached is not None and cached[1] > time.monotonic():
            return cached[0]
        _check_document_url(url)
        document, keep_seconds = await fetch_document(url)
        client = client_of_document(url, document)
        if keep_seconds > 0:
            if len(self._documents) >= MAX_CACHED_DOCUMENTS:
                self._documents.pop(next(iter(self._documents)))
            self._documents[url] = (client, time.monotonic() + keep_seconds)
        return client


def _check_document_url(url: str) -> None:
    problem = redirect_uri_problem(url)
    parts = urlsplit(url) if not problem else None
    if parts is not None:
        if parts.path in ("", "/"):
            problem = "has no path"
        elif any(segment in (".", "..") for segment in parts.path.split("/")):
            problem = "has . or .. in its path"
        elif len(url) > MAX_URL_LENGTH:
            problem = "is too long"
    if problem:
        raise OAuthError(INVALID_CLIENT, f"client_id '{url[:MAX_URL_LENGTH]}' {problem}")


def client_of_document(url: str, document: Any) -> Client:
    """The client a metadata document describes; refused unless the document names its own URL."""
    if not isinstance(document, dict) or document.get("client_id") != url:
        raise OAuthError(INVALID_CLIENT, "The client metadata document does not name its own URL as client_id")
    name = _name(document.get("client_name"))
    if not name:
        raise OAuthError(INVALID_CLIENT, "The client metadata document has no client_name")
    if document.get("token_endpoint_auth_method", PUBLIC_CLIENT) != PUBLIC_CLIENT:
        raise OAuthError(INVALID_CLIENT, "Only public clients are accepted (token_endpoint_auth_method none)")
    uris = document.get("redirect_uris")
    if not isinstance(uris, list):
        raise OAuthError(INVALID_CLIENT, "The client metadata document has no redirect_uris")
    # One the client cannot use here does not stop it using the others.
    usable = tuple(uri for uri in uris if redirect_uri_problem(uri) is None)
    return Client(id=url, name=name, uri=website_url(document.get("client_uri")), redirect_uris=usable,
                  verified_host=urlsplit(url).hostname)


async def _public_address(host: str, port: int) -> str:
    """The address to connect to. Refused when the host has any that is not public: the URL comes
    from outside, and must not make Kirak call its own network or a cloud metadata service."""
    try:
        answers = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        answers = []
    addresses = [ipaddress.ip_address(answer[4][0].split("%")[0]) for answer in answers]
    public = [address for address in addresses
              if (getattr(address, "ipv4_mapped", None) or address).is_global and not address.is_multicast]
    if not addresses or len(public) != len(addresses):
        raise OAuthError(INVALID_CLIENT, f"The client metadata document's host '{host}' has no public address")
    return str(public[0])


def _keep_seconds(cache_control: str) -> int:
    """How long a document may be reused, from its Cache-Control header."""
    directives = cache_control.lower()
    if "no-store" in directives or "no-cache" in directives:
        return 0
    max_age = _MAX_AGE.search(directives)
    return min(int(max_age.group(1)), MAX_DOCUMENT_CACHE_SECONDS) if max_age else DOCUMENT_CACHE_SECONDS


async def fetch_document(url: str) -> Tuple[Any, int]:
    """(the JSON at url, seconds to keep it). It connects to the address that was checked, so a
    DNS answer that changes in between is not followed, and follows no redirect."""
    parts = urlsplit(url)
    address = await _public_address(parts.hostname, parts.port or _HTTPS_PORT)
    target = httpx.URL(url).copy_with(host=address)
    headers = {"Accept": "application/json", "Host": parts.netloc}
    body = b""
    try:
        async with asyncio.timeout(DOCUMENT_TIMEOUT_SECONDS):
            async with http.client(timeout=DOCUMENT_TIMEOUT_SECONDS, allowed_hosts=[target.host],
                                   trust_env=False) as client:
                async with client.stream("GET", target, headers=headers,
                                         extensions={"sni_hostname": parts.hostname}) as response:
                    if response.status_code != 200:
                        raise OAuthError(INVALID_CLIENT,
                                         f"The client metadata document answered {response.status_code}")
                    async for chunk in response.aiter_bytes():
                        body += chunk
                        if len(body) > MAX_DOCUMENT_BYTES:
                            raise OAuthError(INVALID_CLIENT, "The client metadata document is too large")
                    cache_control = response.headers.get("cache-control", "")
        return json.loads(body), _keep_seconds(cache_control)
    except (httpx.HTTPError, TimeoutError) as exc:
        logger.warning("Client metadata document %s could not be read: %s", url, type(exc).__name__)
        raise OAuthError(INVALID_CLIENT, "The client metadata document could not be read") from exc
    except ValueError as exc:
        raise OAuthError(INVALID_CLIENT, "The client metadata document is not JSON") from exc

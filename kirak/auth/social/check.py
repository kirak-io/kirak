# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Credential check of a social login backend: do its client id and secret work?

    await check_social_backend(
        "google-oauth2",
        {"client_id": "...", "redirect_uri": "https://api.example.com/auth/google-oauth2/callback"},
        {"SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET": "..."},
    )

settings are the backend's kirak.json auth.social block, secrets its secret environment
variables by name (the catalog's secret_env_var); nothing is read from kirak.json or the
environment. The backend is built with Kirak's strategy, as login builds it.

OAuth2 and OpenID Connect (most backends): the backend's own token request -- its URL,
parameters, headers and way of sending the credentials -- with an authorization code that
cannot be valid. RFC 6749 section 5.2 separates the failures:

    answer                                        result
    invalid_grant, or a provider's equivalent     ok: the client credentials were accepted
    invalid_client, unauthorized_client, 401      failed / credentials_invalid
    404 from GitHub (no app has the client id)    failed / credentials_invalid
    redirect_uri_mismatch                         failed / redirect_uri_mismatch
    anything else                                 unverified / check_inconclusive

Facebook and TikTok get a client_credentials token instead, which proves the credentials
outright. OAuth1 asks for a request token (temporary, harmless). Other protocols (SAML,
OpenID 2) have offline checks only. Each check leaves one failed or unused token request in
the provider's logs.
"""
from __future__ import annotations

import asyncio
import importlib
from types import SimpleNamespace
from typing import Any, Awaitable, Dict, Mapping, Optional, Tuple
from urllib.parse import parse_qsl

import httpx

from kirak.auth.social.credentials import (
    APPLE_BACKEND as _APPLE_BACKEND,
    APPLE_REQUIRED as _APPLE_REQUIRED,
    OAUTH1,
    OAUTH2,
    OPENID_CONNECT,
    SECRET_SETTING,
)
from kirak.auth.social.discovery import SocialBackend, find_backend
from kirak.auth.social.settings import setting_prefix
from kirak.auth.social.storage import KirakStorage
from kirak.auth.social.strategy import FastAPIStrategy
from kirak.core.manifest import find_social_settings
from kirak.core.provider_check import (
    CHECK_INCONCLUSIVE,
    CHECK_NOT_SUPPORTED,
    CREDENTIALS_INVALID,
    CREDENTIALS_MALFORMED,
    CREDENTIALS_MISSING,
    DEFAULT_CHECK_TIMEOUT,
    OFFLINE,
    PROVIDER_UNREACHABLE,
    REDIRECT_URI_MISMATCH,
    RESOURCE_NOT_FOUND,
    CheckResult,
    guarded_live,
    http_request,
    provider_error_code,
    scrub_result,
)

# The authorization code sent to the token endpoint: no provider issued it.
INVALID_CODE = "kirak-credential-check-invalid-code"

_TOKEN_PROTOCOLS = (OAUTH2, OPENID_CONNECT)

# Token endpoint error codes by meaning: RFC 6749 section 5.2, plus providers' own names.
_CODE_REJECTED = frozenset({"invalid_grant", "bad_verification_code", "invalid_code"})     # GitHub: bad_...
_CLIENT_REJECTED = frozenset({"invalid_client", "unauthorized_client", "incorrect_client_credentials"})
_REDIRECT_REJECTED = frozenset({"redirect_uri_mismatch", "invalid_redirect_uri"})

# Providers without RFC error codes (Facebook, Instagram) say it in the message. The message
# is only matched here, never returned: providers may echo part of a credential in it.
# Checked in this order: Facebook's redirect mismatch also mentions the verification code.
_REDIRECT_WORDS = ("redirect_uri", "redirect uri")
_CLIENT_WORDS = ("client secret", "client_secret", "client id", "client_id", "application id",
                 "validating application", "invalid platform app")
_CODE_WORDS = ("authorization code", "verification code", "invalid code", "code has expired",
               "code has been used")

# Backends that support the client_credentials grant: the id parameter they take.
_CLIENT_CREDENTIALS = {"facebook": "client_id", "tiktok": "client_key"}
CLIENT_CREDENTIALS_GRANT = "client_credentials"

# Backends whose token endpoint answers HTTP 404 when no app has the client id. Elsewhere a 404 can
# be a wrong URL, which says nothing about the credentials.
_UNKNOWN_CLIENT_IS_404 = frozenset({"github"})

ABSOLUTE_URL_PREFIXES = ("http://", "https://")


async def check_social_backend(
    name: str, settings: Mapping[str, Any], secrets: Mapping[str, str], *,
    live: bool = True, timeout: float = DEFAULT_CHECK_TIMEOUT,
) -> CheckResult:
    """
    Whether a social login backend's client id and secret work.

    name is the backend name used in kirak.json auth.social_providers (e.g. "google-oauth2").
    settings is its auth.social block ({"client_id": ..., "redirect_uri": ...}); secrets
    maps its secret environment variable names to values. live=False runs only the checks
    that need no network. Returns a CheckResult; no secret value is in it.
    """
    result = await _check(name, dict(settings), dict(secrets), live, timeout)
    return scrub_result(result, secrets.values())


async def _check(name: str, settings: Dict[str, Any], secrets: Dict[str, str], live: bool,
                 timeout: float) -> CheckResult:
    found = find_backend(name)
    if found is None:
        return CheckResult.failed(RESOURCE_NOT_FOUND, f"No social login backend is named '{name}'", layer=OFFLINE)
    if found.missing_packages:
        return CheckResult.unverified(CHECK_NOT_SUPPORTED, f"'{found.name}' needs {found.install_hint}",
                                      layer=OFFLINE)
    backend = _build(found, settings, secrets)
    offline = _check_offline(found, backend, settings)
    if offline is not None:
        return offline
    if not live:
        return CheckResult.ok("No problem found without the network", layer=OFFLINE)
    if found.protocol in _TOKEN_PROTOCOLS:
        probe = _probe_token_endpoint(found, backend, timeout, bool(settings.get("redirect_uri")))
    elif found.protocol == OAUTH1:
        probe = _probe_request_token(backend)
    else:
        return CheckResult.unverified(CHECK_NOT_SUPPORTED, f"'{found.name}' uses {found.protocol}, which has no "
                                                           "call that proves the credentials; only the settings "
                                                           "were checked")
    return await guarded_live(_unreachable_as_result(probe), timeout)


async def _unreachable_as_result(probe: Awaitable[CheckResult]) -> CheckResult:
    """social-core reports a connection failure (OpenID Connect discovery, OAuth1) as an
    AuthProviderError with its code; the message carries the provider's URL, so only the code is shown."""
    from social_core.exceptions import AuthProviderError

    from .errors import provider_unreachable

    try:
        return await probe
    except AuthProviderError as exc:
        if not provider_unreachable(exc):
            raise
        return CheckResult.failed(PROVIDER_UNREACHABLE, f"Could not reach the provider ({exc.code})")


def _build(found: SocialBackend, settings: Dict[str, Any], secrets: Dict[str, str]) -> Any:
    """The backend as login builds it, reading its settings from the given block and its
    secrets from the given mapping."""
    kirak = SimpleNamespace(manifest=SimpleNamespace(auth=SimpleNamespace(social={found.name: settings}), base_url=""))
    strategy = FastAPIStrategy(KirakStorage, get_data={"code": INVALID_CODE}, kirak=kirak, environ=secrets)
    module_path, _, class_name = found.class_path.rpartition(".")
    backend_cls = getattr(importlib.import_module(module_path), class_name)
    return backend_cls(strategy, redirect_uri=settings.get("redirect_uri") or None)


def _secret_env_var(found: SocialBackend) -> str:
    return setting_prefix(found.name) + SECRET_SETTING


def _check_offline(found: SocialBackend, backend: Any, settings: Dict[str, Any]) -> Optional[CheckResult]:
    redirect_uri = settings.get("redirect_uri")
    if redirect_uri and not str(redirect_uri).startswith(ABSOLUTE_URL_PREFIXES):
        return CheckResult.failed(CREDENTIALS_MALFORMED, "redirect_uri must be an absolute http(s) URL", layer=OFFLINE)
    if found.protocol not in _TOKEN_PROTOCOLS + (OAUTH1,):
        return None
    if found.name == _APPLE_BACKEND:
        missing = [key for setting, key in _APPLE_REQUIRED.items() if not backend.setting(setting)]
        if missing:
            return CheckResult.failed(CREDENTIALS_MISSING, f"Not set: {', '.join(missing)}", layer=OFFLINE)
    if not backend.setting(SECRET_SETTING):
        return CheckResult.failed(CREDENTIALS_MISSING, f"The client secret ({_secret_env_var(found)}) is not set",
                                  layer=OFFLINE)
    try:
        # Apple builds its client secret here: a JWT signed with the private key.
        client_id, _ = backend.get_key_and_secret()
    except Exception as exc:  # reported: an unusable key is a result, not an error
        return CheckResult.failed(CREDENTIALS_MALFORMED, f"The client secret cannot be used ({type(exc).__name__})",
                                  layer=OFFLINE)
    if not client_id:
        return CheckResult.failed(CREDENTIALS_MISSING, "The client id is not set", layer=OFFLINE)
    return None


def _token_request(found: SocialBackend, backend: Any) -> Tuple[str, str, Dict[str, Any]]:
    """(method, url, httpx keyword arguments) of the backend's token request, built the way
    its auth_complete() builds it. Blocking: OpenID Connect reads its discovery document."""
    url = backend.access_token_url()
    id_field = _CLIENT_CREDENTIALS.get(found.name)
    if id_field:
        client_id, client_secret = backend.get_key_and_secret()
        params = {id_field: client_id, "client_secret": client_secret, "grant_type": CLIENT_CREDENTIALS_GRANT}
    else:
        params = backend.auth_complete_params(None)
    kwargs: Dict[str, Any] = {"headers": dict(backend.auth_headers())}
    if backend.ACCESS_TOKEN_METHOD == "GET":
        kwargs["params"] = params
    elif getattr(backend, "ACCESS_TOKEN_PAYLOAD", "form") == "json":
        kwargs["json"] = params
    else:
        kwargs["data"] = params
    credentials = None if id_field else backend.auth_complete_credentials()
    if credentials:
        kwargs["auth"] = tuple(credentials)
    return backend.ACCESS_TOKEN_METHOD, url, kwargs


async def _probe_token_endpoint(found: SocialBackend, backend: Any, timeout: float,
                                redirect_given: bool) -> CheckResult:
    method, url, kwargs = await asyncio.to_thread(_token_request, found, backend)
    response = await http_request(method, url, timeout=timeout, **kwargs)
    result = classify_token_response(response, found.name in _CLIENT_CREDENTIALS,
                                     found.name in _UNKNOWN_CLIENT_IS_404)
    if result.code == REDIRECT_URI_MISMATCH and not redirect_given:
        # Without redirect_uri social-core sends http://localhost; login derives one from base_url.
        return CheckResult.unverified(CHECK_INCONCLUSIVE, "The provider refused the redirect URI; pass the "
                                                          "redirect_uri login uses to check it", **result.detail)
    return result


def classify_token_response(response: httpx.Response, client_credentials: bool = False,
                            unknown_client_is_404: bool = False) -> CheckResult:
    """The result for a token endpoint's answer to the check's request."""
    body = _body(response)
    detail: Dict[str, Any] = {"provider_status": response.status_code}
    code, message = _error(body)
    if code:
        detail["provider_code"] = code
    if client_credentials and response.is_success and body.get("access_token"):
        return CheckResult.ok("The provider issued a client_credentials token", **detail)
    normalized = (code or "").lower()
    if normalized in _CODE_REJECTED:
        return CheckResult.ok("The provider accepted the client credentials (and refused the test code)", **detail)
    if normalized in _CLIENT_REJECTED:
        return CheckResult.failed(CREDENTIALS_INVALID, "The provider rejected the client id or secret", **detail)
    if normalized in _REDIRECT_REJECTED:
        return CheckResult.failed(REDIRECT_URI_MISMATCH, "The provider rejected redirect_uri", **detail)
    words = message.lower()
    if any(w in words for w in _REDIRECT_WORDS):
        return CheckResult.failed(REDIRECT_URI_MISMATCH, "The provider rejected redirect_uri", **detail)
    if any(w in words for w in _CLIENT_WORDS):
        return CheckResult.failed(CREDENTIALS_INVALID, "The provider rejected the client id or secret", **detail)
    if not client_credentials and any(w in words for w in _CODE_WORDS):
        return CheckResult.ok("The provider accepted the client credentials (and refused the test code)", **detail)
    if response.status_code == 401:
        return CheckResult.failed(CREDENTIALS_INVALID, "The provider rejected the client id or secret", **detail)
    if unknown_client_is_404 and response.status_code == 404:
        return CheckResult.failed(CREDENTIALS_INVALID, "The provider does not know this client id", **detail)
    return CheckResult.unverified(CHECK_INCONCLUSIVE, f"The token endpoint answered HTTP {response.status_code} "
                                                      "in a way the check cannot classify", **detail)


def _body(response: httpx.Response) -> Dict[str, Any]:
    """The answer as a dict: JSON, or a form-encoded body (GitHub without an Accept header)."""
    try:
        body = response.json()
    except ValueError:
        return dict(parse_qsl(response.text))
    return body if isinstance(body, dict) else {}


def _error(body: Dict[str, Any]) -> Tuple[Optional[str], str]:
    """(error code, error message) from the shapes providers use."""
    error = body.get("error")
    if isinstance(error, dict):   # Facebook: {"error": {"message", "type", "code"}}
        code = error.get("code") or error.get("type")
        return (str(code) if code is not None else None), str(error.get("message") or "")
    message = body.get("error_description") or body.get("error_message") or body.get("message") or ""
    code = error or body.get("error_type")
    return (str(code) if code else None), str(message)


async def _probe_request_token(backend: Any) -> CheckResult:
    """OAuth1: ask for a request token, which needs the consumer key and secret."""
    import requests

    try:
        await asyncio.to_thread(backend.unauthorized_token)
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else None
        detail = {"provider_status": status}
        if exc.response is not None:
            code = provider_error_code(httpx.Response(status, content=exc.response.content))
            if code:
                detail["provider_code"] = code
        if status == 401:
            return CheckResult.failed(CREDENTIALS_INVALID, "The provider rejected the consumer key or secret",
                                      **detail)
        return CheckResult.unverified(CHECK_INCONCLUSIVE, f"The request token endpoint answered HTTP {status}",
                                      **detail)
    return CheckResult.ok("The provider issued a request token (consumer key and secret accepted)")


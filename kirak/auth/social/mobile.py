# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Mobile social sign-in: proof that what a native SDK returned was issued to this app.

A provider's user API accepts an access token issued to any app, so a token from another
app the user once signed in to could be replayed here as that user. The mobile route
therefore accepts only what Kirak can bind to this app, for any social-core backend:

    id_token      OpenID Connect backends, google-oauth2, apple-id: signature, issuer,
                  expiry and audience (auth.social.<provider>.audience, default client_id)
    code          every OAuth 2 backend: an authorization code the native SDK returned,
                  exchanged with this app's client secret, the same exchange as the web
                  callback (with the SDK's code_verifier and redirect_uri when it used them)
    access_token  facebook only: sent with appsecret_proof, which only this app can compute

Anything else (a bare access token, OAuth 1, SAML, ...) is refused; it can use the web flow.

An ID token may also carry a nonce (auth.social.<provider>.nonce): the app gives
SHA-256(raw nonce) to the SDK and sends the raw nonce with the token. Each nonce signs in
once, so a token that leaked cannot be replayed.
"""

from __future__ import annotations

import hashlib
import hmac
import time
from typing import Any, Dict, List, Optional, Tuple

import jwt
import requests
from social_core.backends.apple import AppleIdAuth
from social_core.backends.facebook import FacebookOAuth2
from social_core.backends.google import GoogleOAuth2
from social_core.backends.oauth import BaseOAuth2, BaseOAuth2PKCE
from social_core.backends.open_id_connect import OpenIdConnectAuth
from social_core.exceptions import AuthException, AuthProviderError

from kirak.core.exceptions import AuthenticationError, KirakException, ValidationError

from .errors import provider_unreachable

GOOGLE_JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
GOOGLE_ISSUERS = ("accounts.google.com", "https://accounts.google.com")
_REQUIRED_CLAIMS = ["aud", "exp", "iat", "iss", "sub"]
_CLOCK_SKEW_SECONDS = 60  # tolerated difference between this server's clock and the provider's
# A used nonce is remembered until its token expires. A token valid longer than this is
# refused, since the store could forget the nonce while the token still signs in.
_MAX_NONCE_LIFETIME_SECONDS = 24 * 60 * 60

ID_TOKEN = "id_token"
ACCESS_TOKEN = "access_token"
CODE = "code"

NONCE_OPTIONAL = "optional"
NONCE_REQUIRED = "required"

_google_keys: Optional[jwt.PyJWKClient] = None  # created on first use; caches Google's keys


def accepted_tokens(backend: Any) -> Tuple[str, ...]:
    """What the mobile route accepts from this backend's native SDK, in order of preference."""
    if isinstance(backend, (AppleIdAuth, GoogleOAuth2, OpenIdConnectAuth)):
        return (ID_TOKEN, CODE)
    if isinstance(backend, FacebookOAuth2):
        return (ACCESS_TOKEN, CODE) if backend.setting("APPSECRET_PROOF", True) else (CODE,)
    if isinstance(backend, BaseOAuth2):
        return (CODE,)
    return ()


def choose_token(backend: Any, provider: str, payload: Dict[str, Any]) -> Tuple[str, str]:
    """(kind, value) of what the app sent, or a refusal when this backend's tokens cannot be
    bound to this app or none of the accepted ones was sent."""
    kinds = accepted_tokens(backend)
    if not kinds:
        raise KirakException(
            f"Provider '{provider}' cannot be used for mobile sign-in: its native sign-in gives "
            "nothing Kirak can check was issued to this app. Use the web sign-in flow with redirect_to.",
            code="MOBILE_SIGN_IN_NOT_SUPPORTED",
            status_code=400,
        )
    for kind in kinds:
        value = str(payload.get(kind) or "").strip()
        if value:
            return kind, value
    if payload.get(ACCESS_TOKEN):
        # Any app's access token works with the provider's user API: never proof of this app.
        raise KirakException(
            f"Provider '{provider}' does not accept an access_token for mobile sign-in; send "
            f"{' or '.join(kinds)}.",
            code="MOBILE_SIGN_IN_NOT_SUPPORTED",
            status_code=400,
        )
    raise ValidationError(f"{' or '.join(kinds)} is required for {provider}")


def supports_pkce(backend: Any) -> bool:
    """Whether the backend sends a PKCE code_verifier with its code exchange. social-core's
    others (GitHub, Discord, ...) never do: a code obtained with a code_challenge could not be
    exchanged, or the verifier would be silently dropped."""
    return isinstance(backend, BaseOAuth2PKCE) and bool(backend.setting("USE_PKCE", default=backend.DEFAULT_USE_PKCE))


def refuse_verifier_without_pkce(backend: Any, provider: str, code_verifier: str) -> None:
    if code_verifier and not supports_pkce(backend):
        raise KirakException(
            f"Provider '{provider}' does not support PKCE, so code_verifier cannot be used. Start the "
            "authorization without a code_challenge and send the code without code_verifier.",
            code="MOBILE_SIGN_IN_NOT_SUPPORTED",
            status_code=400,
        )


def id_token_audience(backend: Any) -> List[str]:
    """The client ids an ID token may be issued to: auth.social.<provider>.audience, or the
    configured client_id (for Google, the web client id Google Sign-In uses as server client id)."""
    audience = backend.setting("AUDIENCE", None) or backend.setting("KEY", None)
    if not audience:
        raise ValidationError(f"Mobile sign-in with {backend.name} needs its client_id (or audience) in kirak.json")
    return [audience] if isinstance(audience, str) else list(audience)


def _unreachable(provider: str) -> KirakException:
    # The provider's keys could not be fetched: the token may be fine, so this is not a 401.
    return KirakException(
        f"Could not reach {provider} to check the sign-in. Please try again.",
        code="AUTH_UNAVAILABLE",
        status_code=503,
    )


def verify_google_id_token(id_token: str, audience: List[str]) -> dict:
    """The claims of a Google ID token after checking its signature, issuer, expiry and audience."""
    global _google_keys
    if _google_keys is None:
        _google_keys = jwt.PyJWKClient(GOOGLE_JWKS_URL)
    try:
        signing_key = _google_keys.get_signing_key_from_jwt(id_token)
        return jwt.decode(
            id_token,
            signing_key.key,
            algorithms=["RS256"],
            audience=audience,
            issuer=GOOGLE_ISSUERS,
            leeway=_CLOCK_SKEW_SECONDS,
            options={"require": _REQUIRED_CLAIMS},
        )
    except jwt.PyJWKClientConnectionError as exc:
        raise _unreachable("Google") from exc
    except jwt.PyJWTError as exc:
        raise AuthenticationError(
            f"The Google ID token is not valid for this app: {exc}", code="SOCIAL_AUTH_FAILED"
        ) from exc


def verify_oidc_id_token(backend: Any, id_token: str) -> dict:
    """The claims of an OpenID Connect backend's ID token, checked with the backend's own
    discovery document and keys (social-core), against this app's audience list."""
    try:
        key = backend.find_valid_key(id_token)
    except requests.RequestException as exc:
        raise _unreachable(backend.name) from exc
    except jwt.PyJWTError as exc:
        raise AuthenticationError(f"The ID token is malformed: {exc}", code="SOCIAL_AUTH_FAILED") from exc
    if not key:
        raise AuthenticationError("The ID token's signature is not valid.", code="SOCIAL_AUTH_FAILED")
    try:
        return jwt.decode(
            id_token,
            jwt.PyJWK(key).key,
            algorithms=backend.setting("JWT_ALGORITHMS", backend.JWT_ALGORITHMS),
            audience=id_token_audience(backend),
            issuer=backend.id_token_issuer(),
            leeway=_CLOCK_SKEW_SECONDS,
            options={"require": _REQUIRED_CLAIMS},
        )
    except jwt.PyJWTError as exc:
        raise AuthenticationError(
            f"The ID token is not valid for this app: {exc}", code="SOCIAL_AUTH_FAILED"
        ) from exc


def verify_apple_id_token(backend: Any, id_token: str) -> dict:
    """The claims of an Apple ID token, checked by social-core against Apple's published keys,
    this app's client id and Apple's issuer."""
    try:
        return backend.decode_id_token(id_token)
    except AuthProviderError as exc:
        if provider_unreachable(exc):
            raise _unreachable("Apple") from exc
        raise AuthenticationError(
            f"The Apple ID token is not valid for this app: {exc}", code="SOCIAL_AUTH_FAILED"
        ) from exc
    except AuthException as exc:
        raise AuthenticationError(
            f"The Apple ID token is not valid for this app: {exc}", code="SOCIAL_AUTH_FAILED"
        ) from exc
    except requests.RequestException as exc:
        raise _unreachable("Apple") from exc


def id_token_claims(backend: Any, id_token: str) -> dict:
    """The verified claims the nonce check reads. The nonce is spent only after this returns,
    so a token that fails verification cannot record anything. Makes network calls, so it
    runs in the executor thread."""
    if isinstance(backend, GoogleOAuth2):
        return verify_google_id_token(id_token, id_token_audience(backend))
    if isinstance(backend, OpenIdConnectAuth):
        return verify_oidc_id_token(backend, id_token)
    if isinstance(backend, AppleIdAuth):
        return verify_apple_id_token(backend, id_token)
    raise AuthenticationError("This provider's ID token cannot be checked.", code="SOCIAL_AUTH_FAILED")


def nonce_mode(backend: Any) -> str:
    """auth.social.<provider>.nonce: "optional" (checked when the app sends one) or "required"."""
    return backend.setting("NONCE", NONCE_OPTIONAL) or NONCE_OPTIONAL


def check_nonce(claims: dict, raw_nonce: str, mode: str) -> Optional[str]:
    """The token's nonce claim when the app's raw nonce matches it, None when no nonce is in
    play. The app gives SHA-256(raw) to the provider SDK and the raw value to Kirak, so a
    leaked token alone cannot be replayed."""
    expected = str(claims.get("nonce") or "")
    if not raw_nonce:
        # A token made with a nonce is never accepted without it: that would skip the check.
        if expected:
            raise AuthenticationError("The sign-in nonce is missing.", code="NONCE_MISMATCH")
        if mode == NONCE_REQUIRED:
            raise AuthenticationError("This sign-in needs a nonce.", code="NONCE_REQUIRED")
        return None
    hashed = hashlib.sha256(raw_nonce.encode("utf-8")).hexdigest()
    if not expected or not hmac.compare_digest(expected, hashed):
        raise AuthenticationError("The sign-in nonce does not match the token.", code="NONCE_MISMATCH")
    return expected


def nonce_ttl_seconds(claims: dict) -> int:
    """How long a used nonce is remembered: until its token can no longer be accepted."""
    remaining = int(claims.get("exp") or 0) - int(time.time()) + _CLOCK_SKEW_SECONDS
    if remaining > _MAX_NONCE_LIFETIME_SECONDS:
        raise AuthenticationError("The ID token is valid for too long to accept.", code="SOCIAL_AUTH_FAILED")
    return max(remaining, _CLOCK_SKEW_SECONDS)


def code_session(backend_name: str, code: str, code_verifier: str, state: str) -> Tuple[dict, dict]:
    """(request data, session) that let social-core's auth_complete exchange a native SDK's
    code like the web callback does: the state is our own, and the PKCE verifier is the app's."""
    session = {f"{backend_name}_state": state}
    if code_verifier:
        session[f"{backend_name}_code_verifier"] = code_verifier
    return {"code": code, "state": state}, session


def authenticate(backend: Any, kind: str, token: str, claims: Optional[dict] = None) -> Any:
    """Check what the app sent and run the provider part of the sign-in; returns the pipeline's
    SocialIdentity. Makes network calls, so it runs in a worker thread.
    claims are the verified ID token claims from id_token_claims(), when already read."""
    if kind == CODE:
        # The native SDK's redirect_uri is used as given, without social-core's redirect_state.
        backend.REDIRECT_STATE = False
        return backend.auth_complete()
    if isinstance(backend, AppleIdAuth):
        return backend.do_auth(token, response={ID_TOKEN: token})
    if kind == ID_TOKEN:
        claims = claims or id_token_claims(backend, token)
        if isinstance(backend, OpenIdConnectAuth):
            # Some re-check the raw token from response["access_token"] (facebook-limited-login).
            claims = {**claims, ACCESS_TOKEN: token}
        return backend.strategy.authenticate(backend=backend, response=claims)
    return backend.do_auth(token)

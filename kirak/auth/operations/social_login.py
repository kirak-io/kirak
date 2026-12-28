# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Social login operations.

All providers route through social-core (social-auth-core). Enabled providers
are declared in kirak.json under auth.social_providers and resolved at startup
from the installed backends (kirak/auth/social/discovery.py).

Mobile flow  -- _social_mobile_auth checks the token a native SDK returned with the
               provider's backend and runs the same pipeline as the web callback.
App redirect -- a login started with redirect_to ends in a redirect to the app with a
               one-time code, which _social_exchange_code trades for tokens.

Both sign-in flows have two parts: social-core's provider part (code exchange, profile,
ID token) runs in a worker thread and ends in a SocialIdentity (social/pipeline.py); the
account part (find, link or create the user) is async code (social/accounts.py).
"""

from __future__ import annotations

import asyncio
import hmac
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import requests
from social_core.exceptions import AuthConfigurationError, AuthProviderError

from ..social.errors import provider_unreachable
from ..utils.social import public_user, record_social_login
from ..utils.token_blacklist import use_once
from .session import _start_session
from kirak.core.oauth import encode_oauth_state, verify_and_decode_oauth_state
from ..social import FastAPIStrategy, KirakStorage, accounts, mobile, redirect
from ..social.pipeline import identity_from
from ..social.oidc import with_stateless_nonce
from ..social.pkce import PKCE_KEY_SETTING, with_stateless_pkce
from ..social.state import with_stateless_state
from kirak.core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.manifest import find_social_settings
from kirak.core.exceptions import ConfigurationError, KirakException, ValidationError, AuthenticationError


def _load_backend_class(backend_path: str) -> Any:
    """Import and return a social-core backend class from its dotted path."""
    module_path, class_name = backend_path.rsplit(".", 1)
    import importlib
    mod = importlib.import_module(module_path)
    return with_stateless_state(with_stateless_pkce(with_stateless_nonce(getattr(mod, class_name))))


def _redirect_uri_for(provider: str, manifest, mount_path: str) -> str:
    """Return the redirect URI for a provider.

    Resolution order:
      1. auth.social.<provider>.redirect_uri in kirak.json
         (hyphens in the provider name are converted to underscores)
      2. Auto-derived from base_url in kirak.json and the auth routes' mount path:
         {base_url}{mount_path}/{provider}/callback (mount_path is "/auth" by default)
    """
    configured = find_social_settings(manifest.auth.social, provider).get("redirect_uri", "")
    if configured:
        return configured
    if manifest.base_url:
        return f"{manifest.base_url}{mount_path}/{provider}/callback"
    return ""


# ---------------------------------------------------------------------------
# social-core flow -- initiate (generate auth URL)
# ---------------------------------------------------------------------------

async def _social_login(
    auth: Any,
    model_name: str,
    params: Dict[str, Any],
    current_user: Any = None,
) -> Dict[str, Any]:
    """Initiate social login -- returns an authorization URL."""
    provider = params.get("provider", "").lower()

    if not provider:
        raise ValidationError("Social provider is required")

    if provider not in auth._enabled_providers:
        raise ValidationError(
            f"Provider '{provider}' is not enabled. "
            f"Add it to social_providers in kirak.json."
        )

    auth.logger.debug(f"[SOCIAL_LOGIN] Initiating {provider} auth flow")

    try:
        if not hasattr(auth, "config") or not auth.config.jwt_secret_key:
            raise KirakException("JWT secret key not configured",
                                 code="INTERNAL_ERROR", status_code=500)

        platform = params.get("platform")
        flow = params.get("flow")
        device_token = params.get("device_token")
        redirect_to = str(params.get("redirect_to") or "").strip()
        code_challenge = str(params.get("code_challenge") or "").strip()
        if redirect_to:
            allowed = [*(auth.config.redirect_urls or ()), *auth.own_redirect_urls]
            redirect.check_sign_in_request(allowed, redirect_to, code_challenge,
                                           params.get("code_challenge_method"))

        # HMAC-signed state -- self-contained, no server-side session needed
        state = encode_oauth_state(
            secret=auth.config.jwt_secret_key,
            platform=platform,
            flow=flow,
            device_token=device_token,
            redirect_to=redirect_to or None,
            code_challenge=code_challenge or None,
        )

        redirect_uri = _redirect_uri_for(provider, auth.kirak.manifest, auth.mount_path)
        backend_cls = _load_backend_class(auth._enabled_providers[provider])

        # social-core's validate_state() reads session[f"{backend.name}_state"],
        # not session["state"]. Pre-load with the backend-specific key so that
        # our HMAC state is used verbatim (no random state generated).
        strategy = FastAPIStrategy(
            storage_class=KirakStorage,
            session={f"{backend_cls.name}_state": state},
            settings_override={PKCE_KEY_SETTING: auth.config.jwt_secret_key},
            kirak=auth.kirak,
        )

        backend = backend_cls(strategy, redirect_uri=redirect_uri or None)

        auth_url: str = backend.auth_url()

        auth.logger.debug(
            f"[SOCIAL_LOGIN] {provider} auth URL generated "
            f"(platform={platform}, flow={flow})"
        )
        return create_success_response(
            data={
                "authorization_url": auth_url,
                "state": state,
                "provider": provider,
            },
            message=f"{provider} authorization URL generated",
        )

    except KirakException:
        raise
    except Exception as exc:
        auth.logger.error(f"[SOCIAL_LOGIN] {provider} error: {exc}", exc_info=True)
        raise _login_failure(provider, exc) from exc


_URL_SETTING_ERRORS = (requests.exceptions.MissingSchema, requests.exceptions.InvalidSchema,
                       requests.exceptions.InvalidURL)


def _login_failure(provider: str, exc: Exception) -> KirakException:
    """What went wrong starting a sign-in. A missing setting is the app's configuration; some
    backends (OAuth 1, OpenID 2) call the provider at /login, and its failure is a 502. The
    exception text is only logged: it can carry the provider's URL and keys."""
    if isinstance(exc, AuthConfigurationError) and exc.code == "missing_setting":
        key = f"auth.social.{provider}.{str(exc.parameter).lower()}"
        return ConfigurationError(
            f"Social provider '{provider}' is missing a setting: set {key} in kirak.json "
            "(the Social Providers Reference lists each provider's settings).", config_key=key)
    if isinstance(exc, _URL_SETTING_ERRORS) or (isinstance(exc, AuthConfigurationError) and exc.code == "invalid_setting"):
        return ConfigurationError(
            f"Social provider '{provider}' is missing a URL setting, or its value is not a URL; set it in "
            f"auth.social.{provider} in kirak.json (the Social Providers Reference lists each provider's settings).",
            config_key=f"auth.social.{provider}")
    if isinstance(exc, (requests.exceptions.RequestException, AuthProviderError)):
        return KirakException(
            f"Could not start the sign-in with {provider}: the provider could not be reached or refused the "
            "request. Please try again.", code="SOCIAL_PROVIDER_ERROR", status_code=502)
    return KirakException(
        f"Failed to initiate {provider} login. Please try again.", code="INTERNAL_ERROR", status_code=500)


def _provider_is_down(exc: Exception) -> bool:
    """The provider could not be reached or failed on its side. A 4xx answer (a refused or reused
    code, a wrong secret) is not that: the user or the app has to act, so it stays a 401."""
    if provider_unreachable(exc):
        return True
    if isinstance(exc, requests.exceptions.HTTPError):
        return exc.response is None or exc.response.status_code >= 500
    return isinstance(exc, requests.exceptions.RequestException)


def _finish_failure(provider: str, exc: Exception, message: str) -> KirakException:
    """What went wrong finishing a sign-in. The exception text is only logged: it can carry the
    provider's URL and the code."""
    if _provider_is_down(exc):
        return KirakException(
            f"Could not finish the sign-in with {provider}: the provider could not be reached or failed. "
            "Please try again.", code="SOCIAL_PROVIDER_ERROR", status_code=502)
    return AuthenticationError(message, code="SOCIAL_AUTH_FAILED")


# ---------------------------------------------------------------------------
# social-core flow -- callback (exchange code, run pipeline, return tokens)
# ---------------------------------------------------------------------------

_INVALID_STATE = "Invalid or expired OAuth state. Please restart the login flow."


def _same_state(cookie: Optional[str], state: str) -> bool:
    """The state cookie /login set holds this state."""
    return bool(cookie) and hmac.compare_digest(str(cookie).encode(), state.encode())


async def _social_callback(
    auth: Any,
    model_name: str,
    params: Dict[str, Any],
    current_user: Any = None,
) -> Dict[str, Any]:
    """Handle OAuth callback -- exchange code for tokens and return JWTs."""
    provider = params.get("provider", "").lower()
    code = params.get("code")
    state = params.get("state")
    ip_address = params.get("ip_address")
    user_agent = params.get("user_agent")

    if not provider:
        raise ValidationError("Social provider is required")
    if not code:
        raise ValidationError("Authorization code is required")

    if provider not in auth._enabled_providers:
        raise ValidationError(f"Provider '{provider}' is not enabled.")

    # Validate HMAC state (primary CSRF check -- before touching the DB or provider)
    try:
        state_params = verify_and_decode_oauth_state(
            state or "", auth.config.jwt_secret_key
        )
    except ValueError as exc:
        auth.logger.warning(f"[SOCIAL_CALLBACK] Invalid OAuth state: {exc}")
        raise ValidationError(_INVALID_STATE)

    # Login CSRF: without this, an attacker's callback link signs any browser in as the
    # attacker. A redirect_to sign-in is bound to the app by PKCE instead.
    if not state_params.redirect_to and not _same_state(params.get("state_cookie"), state):
        auth.logger.warning("[SOCIAL_CALLBACK] OAuth state was not started in this browser")
        raise ValidationError(_INVALID_STATE)

    auth.logger.debug(
        f"[SOCIAL_CALLBACK] {provider} callback -- state verified "
        f"(platform={state_params.platform}, flow={state_params.flow})"
    )

    if not hasattr(auth, "kirak") or auth.kirak is None:
        raise KirakException("Kirak instance not configured",
                             code="INTERNAL_ERROR", status_code=500)

    if not await use_once(auth.kirak, f"oauth_state:{state_params.csrf_token}", state_params.expires_at):
        auth.logger.warning("[SOCIAL_CALLBACK] OAuth state was already used")
        raise ValidationError(_INVALID_STATE)

    try:
        redirect_uri = _redirect_uri_for(provider, auth.kirak.manifest, auth.mount_path)
        backend_cls = _load_backend_class(auth._enabled_providers[provider])

        # Our HMAC check above is the real CSRF guard. We still pre-load the
        # backend-specific session key so social-core's validate_state() passes.
        strategy = FastAPIStrategy(
            storage_class=KirakStorage,
            get_data={"code": code, "state": state or ""},
            post_data=params.get("post_data"),
            session={f"{backend_cls.name}_state": state or ""},
            settings_override={PKCE_KEY_SETTING: auth.config.jwt_secret_key},
            kirak=auth.kirak,
        )

        backend = backend_cls(strategy, redirect_uri=redirect_uri or None)

        # Provider part (blocking HTTP) in a thread; the account part on the event loop.
        identity = identity_from(await asyncio.to_thread(backend.auth_complete))
        user_dict = await accounts.sign_in(auth, identity)
        await record_social_login(auth.kirak, user_dict["id"], state_params.device_token)

        auth.logger.debug(
            f"[SOCIAL_CALLBACK] {provider} authentication successful "
            f"for user_id={user_dict.get('id')}"
        )

        if state_params.redirect_to:
            # Back to the app with a one-time code; the tokens are made when it is exchanged.
            code = redirect.issue_code(
                auth.config.verification_key, user_dict["id"], state_params.redirect_to,
                state_params.code_challenge, state_params.flow, state_params.platform)
            return create_success_response(data={
                "user": public_user(user_dict),
                "flow": state_params.flow,
                "platform": state_params.platform,
                "redirect_url": redirect.with_query(state_params.redirect_to, {"code": code}),
            }, message="Sign-in code issued")

        return await _start_session(auth, user_dict, ip_address, user_agent,
                                    flow=state_params.flow, platform=state_params.platform)

    except KirakException:
        raise
    except Exception as exc:
        auth.logger.error(
            f"[SOCIAL_CALLBACK] {provider} pipeline error: {exc}", exc_info=True
        )
        raise _finish_failure(provider, exc, "Social authentication failed. Please try again.") from exc


# ---------------------------------------------------------------------------
# Mobile flow -- a native SDK signed the user in; the provider's token proves who it is
# ---------------------------------------------------------------------------

def _apple_user_data(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Apple gives the user's name only to the app, on the first sign-in; its backend reads
    it from the request's "user" field, as in the web form post. Names are not identity."""
    first_name = str(payload.get("first_name") or "").strip()
    last_name = str(payload.get("last_name") or "").strip()
    if not (first_name or last_name):
        return {}
    return {"user": json.dumps({"name": {"firstName": first_name, "lastName": last_name}})}


async def _use_nonce(auth: Any, backend: Any, claims: Dict[str, Any], raw_nonce: str) -> None:
    """Check the ID token's nonce and spend it, so the token signs in only once."""
    hashed = mobile.check_nonce(claims, raw_nonce, mobile.nonce_mode(backend))
    if not hashed:
        return
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=mobile.nonce_ttl_seconds(claims))
    if not await use_once(auth.kirak, f"nonce:{hashed}", expires_at):
        raise AuthenticationError("This sign-in was already used. Sign in again.", code="NONCE_REUSED")


async def _social_mobile_auth(
    auth: Any,
    model_name: str,
    params: Dict[str, Any] | None = None,
    current_user: Any = None,
) -> Dict[str, Any]:
    """
    Sign in with what a native provider SDK returned (Google, Apple, Facebook, ...).

    Only what Kirak can bind to this app is accepted (see kirak/auth/social/mobile.py): an
    id_token from an OpenID Connect backend, google-oauth2 or apple-id (signature, issuer,
    expiry, audience), an authorization code from any OAuth 2 backend (exchanged with this
    app's client secret), or facebook's access_token (sent with appsecret_proof). The same
    pipeline as the web callback then finds, links or creates the account, so the account is
    the one the provider vouches for; nothing in the body is taken as identity.

    Expected params:
    - provider: str (required, a provider in auth.social_providers)
    - one of: id_token, code, access_token (facebook) - which ones a provider accepts is
      mobile.accepted_tokens()
    - code_verifier, redirect_uri: str (with code, when the native SDK used PKCE / a redirect URI)
    - nonce: str (optional; the raw nonce whose SHA-256 the app gave the SDK; required when
      auth.social.<provider>.nonce is "required" or the token carries a nonce)
    - first_name, last_name: str (optional; used by Apple, which sends the name only to the app)
    - device_token: str (optional)
    - ip_address, user_agent: str (set by the route from the request)
    """
    payload = params or {}
    provider = str(payload.get("provider") or "").lower()
    code = str(payload.get("code") or "").strip()
    ip_address = payload.get("ip_address")
    user_agent = payload.get("user_agent")

    if not provider:
        raise ValidationError("Provider is required")
    if provider not in auth._enabled_providers:
        raise ValidationError(f"Provider '{provider}' is not enabled.")

    if not hasattr(auth, "kirak") or auth.kirak is None:
        auth.logger.error("[MOBILE_AUTH] Kirak not configured")
        raise KirakException("Database connection not configured",
                             code="INTERNAL_ERROR", status_code=500)

    try:
        backend_cls = _load_backend_class(auth._enabled_providers[provider])
        get_data, session = _apple_user_data(payload), {}
        code_verifier = str(payload.get("code_verifier") or "").strip()
        if code:
            code_data, session = mobile.code_session(
                backend_cls.name, code, code_verifier,
                encode_oauth_state(secret=auth.config.jwt_secret_key))
            get_data = {**get_data, **code_data}
        strategy = FastAPIStrategy(
            storage_class=KirakStorage,
            get_data=get_data,
            session=session,
            kirak=auth.kirak,
        )
        # A code is exchanged with the redirect_uri the native SDK used.
        backend = backend_cls(strategy, redirect_uri=str(payload.get("redirect_uri") or "").strip() or None)

        kind, token = mobile.choose_token(backend, provider, payload)
        if kind == mobile.CODE:
            mobile.refuse_verifier_without_pkce(backend, provider, code_verifier)

        claims = None
        if kind == mobile.ID_TOKEN:
            claims = await asyncio.to_thread(mobile.id_token_claims, backend, token)
            await _use_nonce(auth, backend, claims, str(payload.get("nonce") or "").strip())

        identity = identity_from(await asyncio.to_thread(mobile.authenticate, backend, kind, token, claims))
        user = await accounts.sign_in(auth, identity)
        await record_social_login(auth.kirak, user["id"], payload.get("device_token") or None)

        auth.logger.debug(f"[MOBILE_AUTH] Successful authentication for user_id: {user['id']}")
        return await _start_session(auth, user, ip_address, user_agent)

    except KirakException:
        raise
    except Exception as exc:
        auth.logger.error(f"[MOBILE_AUTH] {provider} error: {exc}", exc_info=True)
        raise _finish_failure(provider, exc, "Mobile authentication failed. Please try again.") from exc


# ---------------------------------------------------------------------------
# Code exchange -- the app trades the code from a social sign-in redirect for tokens
# ---------------------------------------------------------------------------

async def _social_exchange_code(
    auth: Any,
    model_name: str,
    params: Dict[str, Any] | None = None,
    current_user: Any = None,
) -> Dict[str, Any]:
    """
    Tokens for the one-time code a social sign-in redirected to the app with
    (kirak/auth/social/redirect.py). Same data as the mobile route.

    Expected params:
    - code: str (required, from the redirect)
    - code_verifier: str (required, the PKCE verifier behind the login's code_challenge)
    - redirect_to: str (required, the redirect_to the login was started with)
    - ip_address, user_agent: str (set by the route from the request)
    """
    payload = params or {}
    record = await redirect.redeem_code(
        auth.kirak,
        auth.config.verification_key,
        str(payload.get("code") or "").strip(),
        str(payload.get("code_verifier") or "").strip(),
        str(payload.get("redirect_to") or "").strip(),
    )

    with as_system():
        result = await auth.kirak.fetch("users", {
            "id": record["user_id"],
            "deleted_at__is_null": True,
        }, limit=1)
    if result.get("statusCode") != 200 or not result.get("data"):
        raise KirakException("The account of this sign-in no longer exists.", code="INVALID_GRANT", status_code=400)
    return await _start_session(auth, result["data"][0], payload.get("ip_address"), payload.get("user_agent"),
                                flow=record.get("flow"), platform=record.get("platform"))

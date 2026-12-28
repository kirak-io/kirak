# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import copy
import json
import os
import jwt
from datetime import datetime, timezone
from typing import Dict, Any, Optional
from ..utils.jwt import RESERVED_ROLE_SIGN_IN, RESERVED_ROLE_TOKEN, verify_signature
from ..utils.token_revocation import check_access_token
from ..utils.account import check_can_sign_in
from ..utils.api_key import API_KEY_PREFIX
from ..utils.api_key_scopes import scope_denial, stored_scopes
from ..utils.datetime import make_timezone_aware
from kirak.core.context import as_system, user_context
from kirak.core import access_levels
from kirak.core.access_levels import SYSTEM_ROLE
from kirak.core.context import set_request_context
from kirak.core.exceptions import AuthenticationError, NotFoundError, KirakException, PermissionDenied
from kirak.core.error_response import create_success_response
from kirak.core.utils.background import run_in_background


# request.state attribute holding (credential, authenticated user) for the request.
_AUTH_CACHE_ATTR = "kirak_auth"
# request.state attribute an MCP server sets to what reads its OAuth access tokens
# (kirak/auth/oauth_server TokenReader). Only there do such tokens identify a caller.
OAUTH_TOKENS_STATE_KEY = "kirak_oauth_tokens"

async def _authenticate_token(auth, model_name: str, token: str) -> Dict[str, Any]:
    """Validate a JWT access token string and return the current user dict."""
    try:
        # The current key, or the previous one during a key rotation; algorithm allowlist only.
        decoded_payload = verify_signature(token, "access")

        user_id = decoded_payload.get('sub')
        role = decoded_payload.get('role')
        token_type = decoded_payload.get('type', 'access')

        if not user_id or not role:
            raise AuthenticationError("Token missing user information", code="INVALID_TOKEN")
        if role == SYSTEM_ROLE:
            raise AuthenticationError(RESERVED_ROLE_TOKEN, code="INVALID_TOKEN")

        if token_type != 'access':
            raise AuthenticationError("Expected access token", code="INVALID_TOKEN")

        # With Redis, a revocation (token_revocation) ends a token before it expires; without it
        # an access token is valid until it expires (auth.access_token_expire_minutes / _hours).
        await check_access_token(user_id, decoded_payload.get("iat"))

    except jwt.ExpiredSignatureError:
        auth.logger.warning("[AUTH] Token expired")
        raise AuthenticationError(
            "Access token has expired. Please refresh your token.",
            code="TOKEN_EXPIRED",
        )
    except jwt.InvalidTokenError as e:
        auth.logger.warning("[AUTH] Invalid token: %s", e)
        raise AuthenticationError("Invalid access token", code="INVALID_TOKEN")
    except KirakException:
        raise
    except Exception as e:
        auth.logger.error("[AUTH] Unexpected error during token validation: %s", e, exc_info=True)
        raise KirakException(
            "An unexpected error occurred during authentication",
            code="INTERNAL_ERROR",
            status_code=500,
        )

    # Identity comes from the signed claims, not the users table: role and email changes
    # take effect when the token is refreshed (refresh_token re-reads the user).
    return create_success_response(
        data={
            "user_id": user_id,
            "email": decoded_payload.get("email"),
            "role": role,
            "token": token,
        },
        message="User authenticated successfully",
    )


async def _authenticate_once(request, credential: str, authenticate):
    """Authenticate `credential` once per HTTP request.

    Every dispatch in a request (hooks calling kirak.fetch, /auth/me) resolves the caller
    again; the result is kept on request.state, keyed by the credential. A copy is returned
    so a caller mutating its current_user cannot change what later dispatches see.
    """
    state = getattr(request, "state", None)
    if state is None:
        return await authenticate()
    cached = getattr(state, _AUTH_CACHE_ATTR, None)
    if not (isinstance(cached, tuple) and cached[0] == credential):
        cached = (credential, await authenticate())
        setattr(state, _AUTH_CACHE_ATTR, cached)
    return copy.deepcopy(cached[1])


_EMPTY_TOKENS = ("null", "none", "undefined")


def cookie_token(auth, request) -> str:
    """The access token in the auth cookie (kirak.json auth.cookie_name), or "" without one."""
    cookie_name = getattr(getattr(auth, "config", None), "cookie_name", None)
    if not cookie_name:
        return ""
    token = (getattr(request, "cookies", {}).get(cookie_name) or "").strip()
    return "" if token.lower() in _EMPTY_TOKENS else token


async def _authenticate_bearer(auth, model_name: str, request) -> Dict[str, Any]:
    """Authenticate the request's access token (claims only, no users query): the
    Authorization: Bearer header, or in cookie mode the auth cookie when there is no header."""
    if not request or not hasattr(request, 'headers'):
        raise AuthenticationError("No request context available", code="MISSING_TOKEN")

    auth_header = request.headers.get('authorization', '').strip()
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
    else:
        token = cookie_token(auth, request)
        if not token:
            raise AuthenticationError("Authorization token required", code="MISSING_TOKEN")
    if not token or token.lower() in _EMPTY_TOKENS:
        raise AuthenticationError("Invalid authorization token", code="INVALID_TOKEN")

    return await _authenticate_once(request, token, lambda: _authenticate_token(auth, model_name, token))


async def _get_current_user(
    auth,
    model_name: str,
    payload: dict = None,
    current_user: dict = None
) -> Dict[str, Any]:
    """The signed-in user's profile (/auth/me): the Bearer identity plus the users row."""
    request = payload.get('request') if isinstance(payload, dict) else None
    identity = (await _authenticate_bearer(auth, model_name, request))["data"]

    try:
        user_data = await get_user_data(auth, identity["user_id"], caller=identity)
        if not user_data:
            raise NotFoundError("User not found", resource_type="user")

        # Kirak's fetch serializer renders datetimes as ISO strings; normalise back.
        created_at = make_timezone_aware(user_data.get("created_at"))
        last_login_at = make_timezone_aware(user_data.get("last_login_at"))

        return create_success_response(
            data={
                "user_id": user_data["id"],
                "email": user_data["email"],
                "phone_number": user_data.get("phone_number"),
                "role": user_data["role"],
                "first_name": user_data.get("first_name"),
                "last_name": user_data.get("last_name"),
                "is_verified": user_data.get("is_verified"),
                "is_active": user_data.get("is_active"),
                "created_at": created_at.isoformat() if created_at else None,
                "last_login_at": last_login_at.isoformat() if last_login_at else None,
            },
            message="User authenticated successfully",
        )

    except KirakException:
        raise
    except Exception as e:
        auth.logger.error("[AUTH] Error fetching user data: %s", e, exc_info=True)
        raise KirakException(
            "Failed to retrieve user data",
            code="USER_DATA_ERROR",
            status_code=500,
        )


_CACHE_MAC = "mac"


def _signed_cache_entry(key_hash: str, entry: Dict[str, Any]) -> Dict[str, Any]:
    """A cache entry with a MAC over it and the key it belongs to: its role and scopes
    are trusted for up to a minute, so someone who can write Redis must not be able to raise
    them, nor copy one key's entry to another key."""
    from kirak.core.utils import signing
    return {**entry, _CACHE_MAC: signing.signature(signing.API_KEY_CACHE, [key_hash, entry])}


def _verified_cache_entry(key_hash: str, raw: Any) -> Optional[Dict[str, Any]]:
    """The cached entry when its MAC matches, else None (then the database is asked)."""
    from kirak.core.utils import signing
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    mac = data.pop(_CACHE_MAC, None)
    return data if signing.verify(signing.API_KEY_CACHE, [key_hash, data], mac) else None


async def _get_current_user_by_api_key(auth, raw_key: str) -> Optional[Dict[str, Any]]:
    """Authenticate a request using an API key sent as the Bearer token.

    Lookup order:
      1. Redis cache (60 s TTL) -- avoids a DB round-trip on every request.
      2. auth_tokens table -- on cache miss.

    Returns a current_user dict on success, or None on failure.
    """
    from ..utils.api_key import hash_api_key, is_well_formed_api_key

    if not is_well_formed_api_key(raw_key):
        return None
    key_hash = hash_api_key(raw_key)
    _CACHE_TTL = 60  # seconds

    # --- Redis cache check ---
    # Entries are keyed by the stored token_hash (what revoke_api_key purges).
    try:
        redis_url = os.getenv("KIRAK_REDIS_URL", "").strip()
        if redis_url:
            from ..utils.redis_client import get_redis_client
            from kirak.core.utils.redis_keys import redis_key
            client = await get_redis_client()
            if client:
                cached = await client.get(redis_key("apikey", key_hash))
                cached_data = _verified_cache_entry(key_hash, cached) if cached else None
                if cached and cached_data is None and auth:
                    auth.logger.warning("[API_KEY_AUTH] A cached API key entry has no valid signature; "
                                        "it is ignored and the key is looked up in the database")
                if cached_data is not None:
                    return {
                        "user_id": cached_data["user_id"],
                        "id": cached_data["user_id"],
                        "email": cached_data.get("email"),
                        "role": cached_data.get("role", "user"),
                        "api_key_scopes": cached_data.get("scopes") or [],
                        "token": None,
                        "status_code": 200,
                    }
    except Exception as exc:
        if auth:
            auth.logger.warning("[API_KEY_AUTH] Redis cache read failed (non-fatal): %s", exc)

    # --- DB lookup ---
    try:
        if not auth or not hasattr(auth, "kirak") or auth.kirak is None:
            return None

        now = datetime.now(timezone.utc).replace(tzinfo=None)

        with as_system():  # no caller yet: this lookup is what identifies them
            token_result = await auth.kirak.fetch("auth_tokens", {
                "token_hash": key_hash,
                "token_type": "api_key",
            }, limit=1)
        row = token_result["data"][0] if token_result.get("data") else None

        if not row:
            return None

        # kirak.fetch returns DATETIME columns as ISO strings.
        expires_at = make_timezone_aware(row.get("expires_at"))
        if expires_at is not None and expires_at.astimezone(timezone.utc).replace(tzinfo=None) < now:
            return None

        token_record_id = row.get("id")
        user_id = row.get("user_id")

        # Fetch user details
        user = await get_user_data(auth, user_id)
        if not user:
            return None
        # A deactivated account's keys stop working, as its sign-in does. Checked here, on the
        # database path, so an inactive account is never cached.
        check_can_sign_in(user)

        # Fire-and-forget: update last_used_at without blocking the request
        run_in_background(_update_last_used(auth, token_record_id))

        result = {
            "user_id": user["id"],
            "id": user["id"],
            "email": user.get("email"),
            "role": user.get("role", "user"),
            "api_key_scopes": stored_scopes(row.get("scopes")),
            "token": None,
            "status_code": 200,
        }

        # Populate Redis cache for subsequent requests
        try:
            redis_url = os.getenv("KIRAK_REDIS_URL", "").strip()
            if redis_url:
                from ..utils.redis_client import get_redis_client
                from kirak.core.utils.redis_keys import redis_key
                client = await get_redis_client()
                if client:
                    await client.set(
                        redis_key("apikey", key_hash),
                        json.dumps(_signed_cache_entry(key_hash, {
                            "user_id": result["user_id"],
                            "email": result["email"],
                            "role": result["role"],
                            "scopes": result["api_key_scopes"],
                        })),
                        ex=_CACHE_TTL,
                    )
        except Exception as exc:
            if auth:
                auth.logger.warning("[API_KEY_AUTH] Redis cache write failed (non-fatal): %s", exc)

        return result

    except KirakException:
        raise
    except Exception as exc:
        if auth:
            auth.logger.error("[API_KEY_AUTH] Unexpected error: %s", exc, exc_info=True)
        return None


async def _update_last_used(auth, token_record_id: str) -> None:
    """Background task: stamp last_used_at on the auth_tokens row."""
    try:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with as_system():
            await auth.kirak.update("auth_tokens", {"id": token_record_id}, {"last_used_at": now})
    except Exception:
        pass  # Non-critical -- don't surface errors from a background bookkeeping task


async def get_user_data(auth, user_id, caller: Optional[Dict[str, Any]] = None):
    """The users row of user_id: read as `caller` (their own row, under the users row rule), or
    as system when there is no caller yet (an API key being looked up)."""
    auth.logger.debug(f"[GET_CURRENT_USER] Fetching user data for id: {user_id}")

    try:
        with (user_context(caller) if caller else as_system()):
            result = await auth.kirak.fetch("users", {"id": user_id}, limit=1)
        rows = result.get("data") or []
        if not rows:
            auth.logger.warning(f"[GET_CURRENT_USER] User not found for id: {user_id}")
            return None
        return rows[0]
    except Exception as e:
        auth.logger.error(f"[GET_CURRENT_USER] Database error: {str(e)}", exc_info=True)
        return None

def get_auth_dependency(auth):
    async def dependency(model_name: str = None, request_or_payload=None):
        caller = await _resolve(model_name, request_or_payload)
        if hasattr(request_or_payload, "headers") and isinstance(caller, dict):
            from kirak.middleware.request_context import record_user_id
            data = caller.get("data") if isinstance(caller.get("data"), dict) else caller
            record_user_id(request_or_payload, data.get("user_id") or data.get("id"))
        return caller

    async def _resolve(model_name: str = None, request_or_payload=None):

        if not auth:
            return {"role": "guest", "token": None, "status_code": 200}

        request = None
        if hasattr(request_or_payload, 'headers'):
            request = request_or_payload
        elif isinstance(request_or_payload, dict) and 'request' in request_or_payload:
            request = request_or_payload.get('request')

        if request and hasattr(request, 'headers'):
            # Priority 1: Bearer credential -- a JWT, or an API key told apart by its prefix.
            auth_header = request.headers.get('authorization', '').strip()
            bearer = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
            if bearer and not bearer.startswith(API_KEY_PREFIX) and bearer.lower() not in ("null", "none", "undefined"):
                oauth_tokens = getattr(getattr(request, "state", None), OAUTH_TOKENS_STATE_KEY, None)
                if oauth_tokens is not None and oauth_tokens.is_oauth_token(bearer):
                    return await _authenticate_once(request, bearer, lambda: oauth_tokens.caller(bearer))
                # A present-but-invalid token must raise, never downgrade to guest.
                return await _authenticate_bearer(auth, model_name, request)

            if bearer.startswith(API_KEY_PREFIX):
                api_key = bearer
                try:
                    result = await _authenticate_once(
                        request, api_key, lambda: _get_current_user_by_api_key(auth, api_key))
                except KirakException:
                    raise  # ACCOUNT_INACTIVE, ACCOUNT_CLOSED
                except Exception as e:
                    auth.logger.error("[GET_AUTH_DEPENDENCY] API key auth error: %s", e, exc_info=True)
                    raise AuthenticationError("Invalid or expired API key", code="INVALID_API_KEY")
                if result and result.get("role") == SYSTEM_ROLE:
                    raise AuthenticationError(RESERVED_ROLE_TOKEN, code="INVALID_API_KEY")
                if result:
                    denial = scope_denial(result.get("api_key_scopes"), request)
                    if denial:
                        raise PermissionDenied(denial)
                    return result
                # Explicit credential provided but rejected -> raise, not guest.
                raise AuthenticationError("Invalid or expired API key", code="INVALID_API_KEY")

            # Priority 2: auth cookie
            token = cookie_token(auth, request)
            if token:
                # A present-but-invalid cookie must raise, not downgrade to guest.
                return await _authenticate_once(
                    request, token, lambda: _authenticate_token(auth, model_name, token))

        # No HTTP request -- check if a WebSocket/background handler set the user via context var
        from kirak.middleware.request_context import current_user_var
        ctx_user = current_user_var.get()
        if ctx_user:
            return ctx_user

        # No credentials -> guest
        return {"role": "guest", "token": None, "status_code": 200}

    return dependency

GUEST_CALLER = {"role": access_levels.GUEST_ROLE, "user_id": None, "token": None}


async def resolve_caller(auth, request) -> Dict[str, Any]:
    """The caller of an HTTP route, as a flat user dict (user_id, email, role, ...); a guest
    without a credential. Every module's routes use this, so all accept the same credentials:
    a Bearer JWT, an API key as the Bearer token, or the auth cookie.

    A credential that is present but invalid raises AuthenticationError (401). The request
    becomes the request context, so Kirak calls made while handling it run as the same caller.
    """
    set_request_context(request)
    caller = await get_auth_dependency(auth)(model_name=None, request_or_payload=request)
    if isinstance(caller.get("data"), dict):
        caller = caller["data"]
    return caller or dict(GUEST_CALLER)


async def current_caller(auth) -> Dict[str, Any]:
    """Who a Kirak call made now runs as, as dispatch decides it: an identity set with
    user_context() outside a request (system also inside one), else the current request's
    caller (with claims code added for that same caller), else guest."""
    from kirak.core.context import get_request_context, get_user_context, with_added_claims

    request = get_request_context()
    preset = get_user_context()
    if preset is not None and (request is None or preset.get("role") == SYSTEM_ROLE):
        return preset
    if request is not None:
        return with_added_claims(await resolve_caller(auth, request), preset)
    return dict(GUEST_CALLER)


async def caller_for_user(auth, user_id: Any) -> Dict[str, Any]:
    """A user's caller dict from their users row read now, as an API key resolves it: so a
    role change or a closed account counts. Raises NOT_FOUND (404), ACCOUNT_CLOSED /
    ACCOUNT_INACTIVE (403), or PERMISSION_DENIED (403) for the reserved system role."""
    user = await get_user_data(auth, user_id)
    if not user:
        raise NotFoundError("User not found")
    check_can_sign_in(user)
    if user.get("role") == SYSTEM_ROLE:
        raise PermissionDenied(RESERVED_ROLE_SIGN_IN)
    return {"user_id": user["id"], "id": user["id"], "email": user.get("email"),
            "role": user.get("role", "user"), "token": None}


def require_access(level: str, caller: Dict[str, Any]) -> None:
    """Raise unless the caller has the access level (kirak.core.access_levels: Guest, User,
    Admin, System): 401 MISSING_TOKEN without a credential, 403 PERMISSION_DENIED otherwise."""
    denial = access_levels.access_denial(level, caller)
    if denial == access_levels.AUTHENTICATION_REQUIRED:
        raise AuthenticationError(denial, code="MISSING_TOKEN")
    if denial:
        raise PermissionDenied(denial)

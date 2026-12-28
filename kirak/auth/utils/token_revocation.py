# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Per-user revocation of access tokens. Redis only.

A logout of every session, a password change or reset, a role change and a deactivation
(an is_active write to false, which account close makes) record the user's
`tokens_valid_after`: the time of the revocation, to the millisecond. An access token whose iat
(also to the millisecond) is at or before it is rejected. The key lives for the access token
lifetime, so it expires once every token it covers has expired.

Only a token issued in the same millisecond as the revocation is rejected though issued after
it. Without KIRAK_REDIS_URL nothing is recorded or checked: access tokens stay valid until they
expire. With Redis configured but unreachable, the check refuses the request (fail closed).

Key: kirak:tokens_valid_after:<user_id>
"""
import logging
import os
from typing import Any, Iterable, Optional

from kirak.core.context import as_system
from kirak.core.exceptions import AuthenticationError, KirakException
from kirak.core.utils.redis_keys import redis_key
from .jwt import access_token_expire_seconds, now_in_milliseconds
from .redis_client import get_redis_client

_logger = logging.getLogger(__name__)
_KEY = "tokens_valid_after"
_API_KEY_CACHE = "apikey"


def _unavailable(exc: BaseException) -> KirakException:
    _logger.error("Redis is configured but unavailable for access tokens: %s", exc)
    return KirakException("Could not verify the session. Please try again.",
                          code="AUTH_UNAVAILABLE", status_code=503)


async def _client() -> Optional[Any]:
    """The Redis client, or None when KIRAK_REDIS_URL is unset."""
    try:
        return await get_redis_client()
    except Exception as exc:
        raise _unavailable(exc) from exc


async def revoke_access_tokens(auth: Any, user_ids: Iterable[Any]) -> None:
    """Reject the access tokens of these users issued up to now (no-op without Redis)."""
    client = await _client()
    if client is None:
        return
    now = now_in_milliseconds()
    ttl = access_token_expire_seconds(auth.config)
    try:
        for user_id in user_ids:
            await client.set(redis_key(_KEY, user_id), now, ex=ttl)
    except Exception as exc:
        raise _unavailable(exc) from exc


async def check_access_token(user_id: Any, issued_at: Optional[float]) -> None:
    """Reject an access token issued at or before the user's revocation (no-op without Redis).
    A token without an iat claim is rejected too once the user has a revocation."""
    client = await _client()
    if client is None:
        return
    try:
        revoked_at = await client.get(redis_key(_KEY, user_id))
    except Exception as exc:
        raise _unavailable(exc) from exc
    if revoked_at is None:
        return
    if issued_at is None or issued_at <= float(revoked_at):
        raise AuthenticationError("Access token has been revoked", code="TOKEN_REVOKED")


async def forget_cached_api_keys(auth: Any, user_id: Any) -> None:
    """Drop the user's API keys from the Redis cache, so a password reset or deactivation stops
    them at once rather than when the cache entry's 60 seconds run out (no-op without Redis).
    Call it before the auth_tokens rows go: the keys are found through them."""
    if not os.getenv("KIRAK_REDIS_URL", "").strip():
        return
    with as_system():
        keys = (await auth.kirak.fetch("auth_tokens", {
            "user_id": user_id,
            "token_type": "api_key",
        }, limit=1000)).get("data") or []
    try:
        client = await get_redis_client()
        if client:
            for row in keys:
                await client.delete(redis_key(_API_KEY_CACHE, row["token_hash"]))
    except Exception as exc:
        auth.logger.warning("[API_KEY_CACHE] Redis cache purge failed (non-fatal): %s", exc)

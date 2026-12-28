# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Redis-backed store of used one-time ids (social sign-in codes, ID token nonces).

Drop-in replacement for the DB-backed TokenBlacklist in token_blacklist.py.
Activated automatically when KIRAK_REDIS_URL is set.

Each id is stored as a Redis key with a TTL equal to its remaining lifetime. Redis
expires the key automatically, so no nightly cleanup job is needed.

Key: kirak:bl:<id>
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

from .redis_client import get_redis_client
from kirak.core.utils.redis_keys import redis_key


class RedisTokenBlacklist:
    """
    Redis-backed one-time id store using per-key TTL.

    Interface-compatible with TokenBlacklist (add_if_absent). Errors propagate: use_once
    fails closed when Redis is unreachable.
    """

    async def add_if_absent(self, jti: str, expires_at: datetime) -> bool:
        """Add jti unless present (SET NX); False when it was already there."""
        client = await _require_client()
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        ttl = max(math.ceil((expires_at - datetime.now(timezone.utc)).total_seconds()), 1)
        return bool(await client.set(redis_key("bl", jti), "1", ex=ttl, nx=True))


async def _require_client():
    client = await get_redis_client()
    if client is None:
        raise RuntimeError("KIRAK_REDIS_URL is set but no Redis client is available")
    return client

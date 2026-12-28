# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Redis-backed one-time code storage, used instead of the auth_codes table when KIRAK_REDIS_URL
is set (kirak/auth/utils/otp.py).

One live code per store key (purpose, user and destination):
    Key:   <prefix>:otp:<store key>
    Value: hash {hash: <otp_hash>, channel: <sms|email>, attempts: <guesses so far>}
    TTL:   seconds until expiry (expired codes clean themselves up)

A guess is checked by one Lua script, so it is atomic: the guess is counted first, a code out
of attempts is refused, and a right code is deleted in the same step, so two requests with the
same code cannot both pass.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

from .redis_client import get_redis_client
from kirak.core.utils.redis_keys import redis_key

# KEYS[1] the code; ARGV[1] the guess's hash, ARGV[2] the attempts allowed. 1 = consumed.
_CONSUME_LUA = """
local stored = redis.call('HGET', KEYS[1], 'hash')
if not stored then return 0 end
local attempts = redis.call('HINCRBY', KEYS[1], 'attempts', 1)
if attempts > tonumber(ARGV[2]) then return 0 end
if stored ~= ARGV[1] then return 0 end
redis.call('DEL', KEYS[1])
return 1
"""


class RedisOtpStore:
    """Redis-backed code store with automatic per-key TTL expiry."""

    @staticmethod
    async def store(store_key: str, otp_hash: str, channel: str, expires_at: datetime) -> bool:
        """Keep the code, replacing the live one of the same store key. True on success, False
        when Redis is not configured or fails (the caller then uses the table)."""
        try:
            client = await get_redis_client()
            if client is None:
                return False

            now = datetime.now(timezone.utc)
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            ttl = math.ceil((expires_at - now).total_seconds())
            if ttl <= 0:
                return False

            key = redis_key("otp", store_key)
            async with client.pipeline(transaction=True) as pipe:
                pipe.delete(key)
                pipe.hset(key, mapping={"hash": otp_hash, "channel": channel, "attempts": 0})
                pipe.expire(key, ttl)
                await pipe.execute()
            return True
        except Exception:
            return False

    @staticmethod
    async def consume(store_key: str, otp_hash: str, max_attempts: int) -> bool:
        """True when otp_hash is the live code's and it had attempts left; it is then deleted.
        False when Redis is unavailable, there is no live code, or the guess is wrong."""
        try:
            client = await get_redis_client()
            if client is None:
                return False
            result = await client.eval(_CONSUME_LUA, 1, redis_key("otp", store_key), otp_hash, max_attempts)
            return int(result) == 1
        except Exception:
            return False

    @staticmethod
    async def forget(store_key: str) -> None:
        """Delete the code, when it could not be sent. Best effort: it expires anyway."""
        try:
            client = await get_redis_client()
            if client is not None:
                await client.delete(redis_key("otp", store_key))
        except Exception:
            pass

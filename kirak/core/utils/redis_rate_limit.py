# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Redis-backed sliding-window rate limiter.

Drop-in replacement for the DB-backed RateLimiter in rate_limit.py.
Activated automatically when KIRAK_REDIS_URL is set.

Uses a Redis sorted set per key where each member is a unique request UUID
and the score is the request timestamp.  The sliding window is enforced by
removing members with scores older than now - window_seconds before counting.

Key: kirak:rl:<key>
TTL on the sorted set matches the window so Redis auto-cleans idle keys.
"""
from __future__ import annotations

import time
import uuid
from typing import Tuple

from .rate_limit import RateLimitExceeded
from .redis_client import get_redis_client
from .redis_keys import redis_key

# Lua script: atomically enforce sliding window and return quota info.
#
# Returns a two-element array:
#   result[1] = remaining (>= 0 means allowed; negative means rejected)
#   result[2] = reset Unix timestamp (when oldest entry ages out) or 0 on reject
#
# When rejected, result[1] = -(retry_after_seconds) -- a precise wait.
_LUA = """
local key     = KEYS[1]
local now     = tonumber(ARGV[1])
local wstart  = tonumber(ARGV[2])
local max_req = tonumber(ARGV[3])
local member  = ARGV[4]
local win_sec = tonumber(ARGV[5])
local record  = tonumber(ARGV[6]) == 1

redis.call('ZREMRANGEBYSCORE', key, 0, wstart)
local count = redis.call('ZCARD', key)

if count >= max_req then
    local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
    local retry_after = win_sec
    if #oldest >= 2 then
        retry_after = math.max(1, math.ceil(tonumber(oldest[2]) + win_sec - now))
    end
    return {-retry_after, 0}
end

if record then
    redis.call('ZADD', key, now, member)
    redis.call('EXPIRE', key, win_sec)
end

local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
local reset_ts = math.ceil(now + win_sec)
if #oldest >= 2 then
    reset_ts = math.ceil(tonumber(oldest[2]) + win_sec)
end

return {max_req - (count + 1), reset_ts}
"""


class RedisRateLimiter:
    """
    Sliding-window rate limiter backed by Redis sorted sets.

    Interface-compatible with RateLimiter so it can be used as a drop-in
    replacement without changing any call sites.
    """

    def __init__(self, max_requests: int, window_seconds: int) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds

    async def check(self, key: str, record: bool = True) -> Tuple[int, int]:
        """
        Check and record a request for key; with record=False, only check it (see RateLimiter.check).

        Returns:
            (remaining, reset_unix_ts) on success.

        Raises:
            RateLimitExceeded: if the request count within the sliding window
                               exceeds max_requests. retry_after is precise.
        """
        client = await get_redis_client()
        if client is None:
            # Redis not configured -- fail open with a placeholder quota
            return self.max_requests - 1, int(time.time()) + self.window_seconds

        rl_key = redis_key("rl", key)
        now = time.time()
        window_start = now - self.window_seconds

        result = await client.eval(
            _LUA, 1, rl_key,
            now, window_start, self.max_requests, str(uuid.uuid4()), self.window_seconds, 1 if record else 0
        )

        remaining = int(result[0])
        reset_ts = int(result[1])

        if remaining < 0:
            raise RateLimitExceeded(retry_after=-remaining)

        return remaining, reset_ts

    async def reset(self, key: str) -> None:
        """Forget key's window: the next check() starts a new one."""
        client = await get_redis_client()
        if client is None:
            raise RuntimeError("KIRAK_REDIS_URL is not set")
        await client.delete(redis_key("rl", key))

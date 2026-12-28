# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Tests for the Redis sliding-window rate limiter."""
import time
from unittest.mock import AsyncMock, patch

import pytest

from kirak.core.utils.rate_limit import RateLimitExceeded
from kirak.core.utils.redis_rate_limit import RedisRateLimiter

_PATCH = "kirak.core.utils.redis_rate_limit.get_redis_client"


def _make_client(eval_result):
    client = AsyncMock()
    client.eval = AsyncMock(return_value=eval_result)
    return client


class TestRedisRateLimiterAllowed:
    async def test_allowed_request_returns_remaining_and_reset(self):
        """Allowed request returns (remaining, reset_ts) without raising."""
        reset_ts = int(time.time()) + 60
        client = _make_client([3, reset_ts])

        with patch(_PATCH, new=AsyncMock(return_value=client)):
            limiter = RedisRateLimiter(max_requests=5, window_seconds=60)
            remaining, returned_ts = await limiter.check("test:key")

        assert remaining == 3
        assert returned_ts == reset_ts

    async def test_fail_open_when_no_redis(self):
        """Returns full quota when Redis client is None (fail-open)."""
        with patch(_PATCH, new=AsyncMock(return_value=None)):
            limiter = RedisRateLimiter(max_requests=10, window_seconds=60)
            remaining, reset_ts = await limiter.check("test:key")

        assert remaining == 9  # max_requests - 1
        assert reset_ts > 0

    async def test_lua_called_with_kirak_rl_key_prefix(self):
        """Lua script receives a kirak:rl:-prefixed key."""
        client = _make_client([4, int(time.time()) + 60])

        with patch(_PATCH, new=AsyncMock(return_value=client)):
            limiter = RedisRateLimiter(max_requests=5, window_seconds=60)
            await limiter.check("login:ip:1.2.3.4")

        redis_key = client.eval.call_args.args[2]
        assert redis_key == "kirak:rl:login:ip:1.2.3.4"

    async def test_lua_called_with_correct_max_requests(self):
        """max_requests is passed as ARGV[3] to the Lua script."""
        client = _make_client([2, int(time.time()) + 30])

        with patch(_PATCH, new=AsyncMock(return_value=client)):
            limiter = RedisRateLimiter(max_requests=3, window_seconds=30)
            await limiter.check("some:key")

        argv_max_req = client.eval.call_args.args[5]
        assert argv_max_req == 3


class TestRedisRateLimiterExceeded:
    async def test_exceeded_raises_rate_limit_exceeded(self):
        """Negative Lua result raises RateLimitExceeded."""
        client = _make_client([-30, 0])

        with patch(_PATCH, new=AsyncMock(return_value=client)):
            limiter = RedisRateLimiter(max_requests=5, window_seconds=60)
            with pytest.raises(RateLimitExceeded):
                await limiter.check("test:key")

    async def test_precise_retry_after_from_lua_result(self):
        """retry_after equals the absolute value returned by Lua."""
        client = _make_client([-45, 0])

        with patch(_PATCH, new=AsyncMock(return_value=client)):
            limiter = RedisRateLimiter(max_requests=5, window_seconds=60)
            with pytest.raises(RateLimitExceeded) as exc_info:
                await limiter.check("test:key")

        assert exc_info.value.retry_after == 45

    async def test_retry_after_of_one_when_lua_returns_minus_one(self):
        """retry_after=1 is the minimum (Lua result -1)."""
        client = _make_client([-1, 0])

        with patch(_PATCH, new=AsyncMock(return_value=client)):
            limiter = RedisRateLimiter(max_requests=5, window_seconds=60)
            with pytest.raises(RateLimitExceeded) as exc_info:
                await limiter.check("test:key")

        assert exc_info.value.retry_after == 1

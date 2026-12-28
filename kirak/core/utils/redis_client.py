# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Shared async Redis client for Kirak utilities.

Initialised once per process when KIRAK_REDIS_URL is set.
All Redis-backed utilities (rate limiter, one-time sign-in codes and nonces, OTP) share
this single connection pool to avoid opening multiple connections.
"""
from __future__ import annotations

import os
import re
import time
import logging
from typing import Any, Optional

_client: Optional[Any] = None
_logger = logging.getLogger("kirak.redis")
_HEALTH_CHECK_INTERVAL = 30
_last_health_check: float = 0.0

# Seconds. Without them a down host costs the OS connect timeout (21 s on Linux) on every call,
# and a request makes several (rate limit, cache).
_CONNECT_TIMEOUT = 1.0
_SOCKET_TIMEOUT = 2.0
# After a failed connect, connecting fails at once for this long instead of waiting again.
_RETRY_AFTER = 5.0
_down_until: float = 0.0

_CREDENTIAL_RE = re.compile(r":[^@/]+@")


def _safe_url(url: str) -> str:
    return _CREDENTIAL_RE.sub(":***@", url)


def _with_breaker(connection_class: type) -> type:
    """The pool's connection class (plain, TLS or unix socket), failing fast while Redis is down.
    Connections already open are not affected."""
    from redis.exceptions import AuthenticationError
    from redis.exceptions import ConnectionError as RedisConnectionError
    from redis.exceptions import TimeoutError as RedisTimeoutError

    def trip() -> None:
        global _down_until
        _down_until = time.monotonic() + _RETRY_AFTER

    class BreakerConnection(connection_class):  # type: ignore[misc, valid-type]
        async def connect(self):
            if self.is_connected:
                return
            if time.monotonic() < _down_until:
                raise RedisConnectionError("Redis is unreachable; not retrying for a few seconds")
            try:
                await super().connect()
            except AuthenticationError:
                raise  # Redis is up; a wrong password is not an outage
            except (RedisConnectionError, RedisTimeoutError):
                trip()
                raise

        async def read_response(self, *args, **kwargs):
            # A Redis that hangs or drops connections after they are open: the failed
            # connection is closed, and reconnecting then fails at once.
            try:
                return await super().read_response(*args, **kwargs)
            except AuthenticationError:
                raise
            except (RedisConnectionError, RedisTimeoutError):
                trip()
                raise

    return BreakerConnection


def _new_client(url: str) -> Any:
    import redis.asyncio as aioredis

    client = aioredis.from_url(
        url, decode_responses=True,
        socket_connect_timeout=_CONNECT_TIMEOUT, socket_timeout=_SOCKET_TIMEOUT,
    )
    pool = client.connection_pool
    pool.connection_class = _with_breaker(pool.connection_class)
    return client


async def get_redis_client() -> Optional[Any]:
    """
    Return the shared async Redis client, creating it on first call.

    Returns None if KIRAK_REDIS_URL is not set, so callers can fall back
    to the DB implementations without raising an error.

    Raises ImportError if redis package is not installed but KIRAK_REDIS_URL is set.

    Performs a liveness ping every _HEALTH_CHECK_INTERVAL seconds. On failure the
    stale client is discarded and a fresh connection is attempted, so transient Redis
    outages are recovered automatically rather than silently propagating bad state.
    """
    global _client, _last_health_check

    # If already connected, health-check and return before touching env or imports.
    if _client is not None:
        now = time.monotonic()
        if (now - _last_health_check) >= _HEALTH_CHECK_INTERVAL:
            try:
                await _client.ping()
                _last_health_check = now
            except Exception as exc:
                _logger.warning("Redis health-check failed -- reconnecting: %s", exc)
                try:
                    await _client.aclose()
                except Exception:
                    pass
                _client = None
        if _client is not None:
            return _client

    url = os.getenv("KIRAK_REDIS_URL", "").strip()
    if not url:
        return None

    try:
        import redis.asyncio  # noqa: F401
    except ImportError as exc:
        raise ImportError(
            "KIRAK_REDIS_URL is set but the redis package is not installed. "
            "Install with: pip install 'kirak[redis]'"
        ) from exc

    client = _new_client(url)
    try:
        await client.ping()
    except Exception:
        await client.aclose()
        raise
    _client = client
    _last_health_check = time.monotonic()
    _logger.info("Redis client connected to %s", _safe_url(url))
    return _client


def _in_chain(exc: BaseException, kind: type) -> bool:
    while exc is not None:
        if isinstance(exc, kind):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


async def _answers_plain_ping(host: str, port: int) -> bool:
    """A Redis reply ("+PONG", "-NOAUTH ...") to PING sent without TLS."""
    import asyncio
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), _CONNECT_TIMEOUT)
    except (OSError, asyncio.TimeoutError):
        return False
    try:
        writer.write(b"PING\r\n")
        line = await asyncio.wait_for(reader.readline(), _SOCKET_TIMEOUT)
        return line[:1] in (b"+", b"-")
    except (OSError, asyncio.TimeoutError):
        return False
    finally:
        writer.close()


async def _completes_tls_handshake(host: str, port: int) -> bool:
    import asyncio
    import ssl
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE  # only asks whether the server speaks TLS
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port, ssl=context), _CONNECT_TIMEOUT)
    except (OSError, asyncio.TimeoutError):
        return False
    writer.close()
    return True


async def report_startup_failure(url: str, exc: BaseException) -> None:
    """Startup could not reach Redis: raise ConfigurationError when the URL can never work,
    else log an ERROR and let the app start (Redis may come up after it)."""
    problem = await _startup_misconfiguration(url, exc)
    if problem:
        from kirak.core.exceptions import ConfigurationError
        raise ConfigurationError(problem) from exc
    _logger.error(
        "Redis at %s is unreachable at startup (%s): sign-ins that record a one-time code or nonce "
        "answer 503 AUTH_UNAVAILABLE until it is back; the key prefix is not checked",
        _safe_url(url), exc,
    )


async def _startup_misconfiguration(url: str, exc: BaseException) -> Optional[str]:
    """Why KIRAK_REDIS_URL can never work, or None when Redis may just be down. A wrong
    password and a TLS mismatch do not fix themselves; an unreachable host may."""
    import ssl
    from redis.asyncio.connection import parse_url
    from redis.exceptions import AuthenticationError
    from redis.exceptions import ConnectionError as RedisConnectionError
    from redis.exceptions import TimeoutError as RedisTimeoutError

    where = _safe_url(url)
    if _in_chain(exc, AuthenticationError):
        return f"Redis at {where} rejected the credentials in KIRAK_REDIS_URL: {exc}"
    if _in_chain(exc, ssl.SSLError):
        return f"TLS with Redis at {where} failed (check the server certificate, or use redis:// for a server without TLS): {exc}"
    options = parse_url(url)
    host, port = options.get("host"), options.get("port", 6379)
    if not host:
        return None  # unix socket
    uses_tls = url.lower().startswith("rediss://")
    if uses_tls and isinstance(exc, RedisTimeoutError) and await _answers_plain_ping(host, port):
        return f"Redis at {where} does not use TLS: use redis:// instead of rediss://"
    if not uses_tls and isinstance(exc, RedisConnectionError) and await _completes_tls_handshake(host, port):
        return f"Redis at {where} only accepts TLS: use rediss:// instead of redis://"
    return None


async def close_redis_client() -> None:
    """Close the shared client. Called on app shutdown."""
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None
        _logger.debug("Redis client closed")

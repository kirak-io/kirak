# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Redis queue backend (optional).

Uses Redis sorted sets where the score is the run_at epoch second.
Requires: pip install kirak[scheduler-redis]

Sorted set key per queue: kirak:jobs:<queue>
Job data stored in hash: kirak:job:<id>
Running set (for stale detection): kirak:running:<queue>
Cron lock (distributed dedup): kirak:cron:lock:<name>, the end of the last claimed minute
"""

import json
import re
import time
import uuid
import asyncio
import logging
from typing import Any, Callable, Dict, Optional, Tuple

from kirak.catalog.specs import scheduler as _specs
from kirak.core.utils.redis_keys import claim_key_prefix, redis_key
from kirak.core.provider_check import CREDENTIALS_INVALID, PROVIDER_TIMEOUT, PROVIDER_UNREACHABLE, CheckResult

from .base import Job, QueueBackend

logger = logging.getLogger("scheduler.redis")


def _queue_key(queue: str) -> str:
    return redis_key("jobs", queue)


def _job_key(job_id: Any) -> str:
    return redis_key("job", job_id)


def _running_key(queue: str) -> str:
    return redis_key("running", queue)


def _cron_lock_key(name: str) -> str:
    return redis_key("cron", "lock", name)


# Recovers one job from the running set, only if it is still running and started before the
# cutoff. A job with attempts left goes back to the queue; one with none left fails, as the
# database backend does. One script keeps the check and the move atomic, so a job that
# finishes meanwhile is not queued again.
# KEYS: running set, queue, job hash. ARGV: job id, cutoff epoch, retry epoch, finished-job TTL.
_RESET_IF_STALE_LUA = """
if redis.call('SISMEMBER', KEYS[1], ARGV[1]) == 0 then return 0 end
local started = tonumber(redis.call('HGET', KEYS[3], 'started_at'))
if started ~= nil and started >= tonumber(ARGV[2]) then return 0 end
redis.call('SREM', KEYS[1], ARGV[1])
local attempts = tonumber(redis.call('HGET', KEYS[3], 'attempts') or '0')
local max_attempts = tonumber(redis.call('HGET', KEYS[3], 'max_attempts') or '0')
if attempts >= max_attempts then
  redis.call('HSET', KEYS[3], 'status', 'failed', 'error', 'lease_expired')
  local ttl = tonumber(ARGV[4])
  if ttl > 0 then redis.call('EXPIRE', KEYS[3], ttl) end
  return 1
end
redis.call('HSET', KEYS[3], 'status', 'pending')
redis.call('ZADD', KEYS[2], ARGV[3], ARGV[1])
return 1
"""

# Claims one minute of a cron: the key holds the end of the last claimed minute, and a claim
# succeeds only for a later minute. The key expires so crons that are gone leave nothing.
# KEYS: lock key. ARGV: slot epoch, end of the slot's minute, expiry seconds.
_CLAIM_CRON_SLOT_LUA = """
local claimed = tonumber(redis.call('GET', KEYS[1]) or '0') or 0
if claimed > tonumber(ARGV[1]) then return 0 end
redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
return 1
"""
_CRON_LOCK_EXPIRY = 24 * 3600

DEFAULT_URL = "redis://localhost:6379"

# Priority is encoded as a sub-second offset: score = run_at - priority * 0.001.
# Clamping to this range keeps the offset within +-0.999 s so priority never
# moves when a job runs -- only the order among jobs due at the same second.
_PRIORITY_CLAMP = 999

# Strips "user:password@" from Redis URLs before logging.
_CREDENTIAL_RE = re.compile(r":[^@/]+@")


def _safe_url(url: str) -> str:
    return _CREDENTIAL_RE.sub(":***@", url)


class RedisBackend(QueueBackend):
    """
    Job queue backed by Redis sorted sets.

    Config keys: redis_ssl (default false); url is a secret read from env
    (default redis://localhost:6379 when unset).

    Score = run_at - (priority * 0.001).  ZRANGEBYSCORE returns ascending
    (lowest score first), so a higher priority value produces a lower score
    and is therefore dequeued first among jobs with the same run_at.

    Atomic claim uses a Lua EVAL script to move a job from pending -> running
    in a single round-trip, preventing double-dequeue under concurrent workers.
    """

    TYPE_NAME = "redis"
    SECRET_FIELDS = _specs.REDIS.secret_fields
    SUPPORTS_TICK = True

    def __init__(self, config: Dict[str, Any], scheduler: Any = None) -> None:
        super().__init__(config, scheduler)
        try:
            import redis.asyncio as aioredis  # noqa: F401
        except ImportError as exc:
            raise ImportError(
                "Redis backend requires the redis package"
            ) from exc

        self._client: Any = None

    def _connection_args(self) -> Tuple[str, Dict[str, Any]]:
        url = self.config.get("url") or DEFAULT_URL
        kwargs: Dict[str, Any] = {"decode_responses": True}
        if self.config.get("redis_ssl", False):
            kwargs["ssl"] = True
        return url, kwargs

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Connects and sends PING, with no retries."""
        import redis.asyncio as aioredis
        from redis.exceptions import AuthenticationError
        from redis.exceptions import ConnectionError as RedisConnectionError
        from redis.exceptions import TimeoutError as RedisTimeoutError

        url, kwargs = self._connection_args()
        client = aioredis.from_url(url, socket_connect_timeout=timeout, socket_timeout=timeout, **kwargs)
        try:
            await client.ping()
        except AuthenticationError:
            return CheckResult.failed(CREDENTIALS_INVALID, "Redis rejected the credentials, or needs a password "
                                                           "the URL does not have")
        except RedisTimeoutError:
            return CheckResult.failed(PROVIDER_TIMEOUT, f"Redis at {_safe_url(url)} did not answer in time")
        except RedisConnectionError as exc:
            return CheckResult.failed(PROVIDER_UNREACHABLE, f"Could not connect to Redis at {_safe_url(url)}: {exc}")
        finally:
            await client.aclose()
        default = " (the default URL: url is not set)" if not self.config.get("url") else ""
        return CheckResult.ok(f"Redis at {_safe_url(url)} answered PING{default}")

    async def connect(self) -> None:
        import redis.asyncio as aioredis

        url, kwargs = self._connection_args()

        max_attempts = 5
        for attempt in range(1, max_attempts + 1):
            try:
                self._client = await aioredis.from_url(url, **kwargs)
                await self._client.ping()
                logger.info("RedisBackend connected to %s", _safe_url(url))
                break
            except Exception as exc:
                if attempt == max_attempts:
                    raise
                delay = attempt * 2  # 2 s, 4 s, 6 s, 8 s
                logger.warning(
                    "RedisBackend connect attempt %d/%d failed (%s); retrying in %d s",
                    attempt,
                    max_attempts,
                    exc,
                    delay,
                )
                await asyncio.sleep(delay)
        await claim_key_prefix(self._client, self._app_base_url())

    def _app_base_url(self) -> Optional[str]:
        kirak = getattr(self.scheduler, "_kirak_instance", None)
        manifest = getattr(kirak, "manifest", None)
        return getattr(manifest, "base_url", None) or None

    async def disconnect(self) -> None:
        if self._client:
            await self._client.aclose()
            logger.debug("RedisBackend disconnected")

    async def enqueue(
        self,
        task: str,
        payload: Dict[str, Any],
        *,
        queue: str = "default",
        priority: int = 0,
        run_at: int,
        max_attempts: int = 3,
    ) -> str:
        self._validate_payload(payload or {})
        job_id = str(uuid.uuid4())
        job_data = {
            "id": job_id,
            "queue": queue,
            "task": task,
            "payload": json.dumps(payload or {}),
            "attempts": "0",
            "max_attempts": str(max_attempts),
            "status": "pending",
        }
        queue_key = _queue_key(queue)
        job_key = _job_key(job_id)

        # Lower score = dequeued first (ZRANGEBYSCORE ascending).
        # Subtracting priority * 0.001 gives higher-priority jobs a lower score
        # so they are returned before lower-priority jobs at the same run_at.
        clamped_priority = max(-_PRIORITY_CLAMP, min(_PRIORITY_CLAMP, priority))
        score = run_at - (clamped_priority * 0.001)

        # MULTI/EXEC transaction: both commands succeed or both fail.
        # Without transaction=True a zadd failure would leave an orphan hash.
        async with self._client.pipeline(transaction=True) as pipe:
            pipe.hset(job_key, mapping=job_data)
            pipe.zadd(queue_key, {job_id: score})
            await pipe.execute()

        return job_id

    async def dequeue(self, queue: str) -> Optional[Job]:
        """Atomically pop the next eligible job via Lua script."""
        now = int(time.time())
        queue_key = _queue_key(queue)
        running_key = _running_key(queue)

        # Atomically move the lowest-score eligible job_id from the sorted set
        # into the running set.  A single EVAL prevents two workers claiming
        # the same job.
        lua = """
        local ids = redis.call('ZRANGEBYSCORE', KEYS[1], 0, ARGV[1], 'LIMIT', 0, 1)
        if #ids == 0 then return nil end
        local id = ids[1]
        redis.call('ZREM', KEYS[1], id)
        redis.call('SADD', KEYS[2], id)
        return id
        """
        job_id = await self._client.eval(lua, 2, queue_key, running_key, now)
        if job_id is None:
            return None

        job_key = _job_key(job_id)
        data = await self._client.hgetall(job_key)
        if not data:
            # Hash is missing (should not happen, but handle gracefully).
            await self._client.srem(running_key, job_id)
            return None

        attempts = int(data.get("attempts", 0)) + 1
        await self._client.hset(job_key, mapping={
            "status": "running", "attempts": str(attempts), "started_at": str(now),
        })

        try:
            payload = json.loads(data.get("payload", "{}"))
        except json.JSONDecodeError as exc:
            logger.error("Corrupted payload for job id=%s: %s -- marking failed", job_id, exc)
            await self._client.hset(
                job_key, mapping={"status": "failed", "error": f"Corrupted payload: {exc}"}
            )
            await self._client.srem(running_key, job_id)
            return None

        return Job(
            id=job_id,
            queue=data.get("queue", queue),
            task=data["task"],
            payload=payload,
            attempts=attempts,
            max_attempts=int(data.get("max_attempts", 3)),
        )

    async def ack(self, job_id: Any) -> None:
        job_key = _job_key(job_id)
        # Fetch queue name from the hash so we update the correct running set,
        # not always the hardcoded "default" queue.
        data = await self._client.hgetall(job_key)
        queue = data.get("queue", "default")
        running_key = _running_key(queue)
        pipe = self._client.pipeline()
        pipe.hset(job_key, "status", "done")
        pipe.srem(running_key, job_id)
        self._expire_finished(pipe, job_key)
        await pipe.execute()

    async def nack(self, job_id: Any, error: str, retry_at: Optional[int]) -> None:
        job_key = _job_key(job_id)
        data = await self._client.hgetall(job_key)
        queue = data.get("queue", "default")
        running_key = _running_key(queue)
        queue_key = _queue_key(queue)

        pipe = self._client.pipeline()
        pipe.hset(job_key, "error", error[:4000])
        pipe.srem(running_key, job_id)

        if retry_at is not None:
            pipe.hset(job_key, "status", "pending")
            pipe.zadd(queue_key, {job_id: retry_at})
        else:
            pipe.hset(job_key, "status", "failed")
            self._expire_finished(pipe, job_key)
        await pipe.execute()

    def _expire_finished(self, pipe: Any, job_key: str) -> None:
        """A finished job's hash is removed by Redis after job_retention_days."""
        ttl = self._finished_job_ttl()
        if ttl > 0:
            pipe.expire(job_key, ttl)

    async def reset_stale(self, queue: str = "default") -> int:
        """Reset jobs orphaned in the running set (crash recovery).

        Only jobs running longer than job_timeout plus a grace period are reset, so jobs
        another app instance is still running are left alone. A job without a start time
        (its hash is missing or incomplete) counts as orphaned.
        """
        running_key = _running_key(queue)
        queue_key = _queue_key(queue)
        now = int(time.time())
        cutoff = now - self._stale_after()
        finished_ttl = self._finished_job_ttl()
        count = 0
        for job_id in await self._client.smembers(running_key):
            count += await self._client.eval(
                _RESET_IF_STALE_LUA, 3, running_key, queue_key, _job_key(job_id),
                job_id, cutoff, now, finished_ttl,
            )
        if count:
            logger.warning("Recovered %d stale running jobs in queue=%s", count, queue)
        return count

    async def next_run_at(self, queue: str) -> Optional[int]:
        """Earliest epoch second the queue needs a tick for: the oldest pending run_at, or the
        stale time of a running job (the database backend uses its lease for the same purpose).
        A running job with no start time is due now, as reset_stale treats it."""
        candidates = []
        pending = await self._client.zrange(_queue_key(queue), 0, 0, withscores=True)
        if pending:
            candidates.append(int(pending[0][1]))
        stale_after = self._stale_after()
        for job_id in await self._client.smembers(_running_key(queue)):
            started = await self._client.hget(_job_key(job_id), "started_at")
            candidates.append(int(started) + stale_after if started is not None else int(time.time()))
        return min(candidates) if candidates else None

    async def start_consuming(self, queue: str, handler: Callable[[Job], Any]) -> None:
        interval = self.scheduler.config.poll_interval
        while True:
            try:
                job = await self.dequeue(queue)
                if job is not None:
                    await handler(job)
                else:
                    await asyncio.sleep(interval)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error("RedisBackend poll error: %s", exc)
                await asyncio.sleep(interval)

    async def try_acquire_cron_lock(self, name: str, *, slot: int) -> bool:
        """
        Claim the firing of cron ``name`` for minute ``slot``.

        Returns True if this instance claimed it (and should fire the cron), False if
        another instance already claimed this minute or a later one.
        """
        lock_key = _cron_lock_key(name)
        claimed = await self._client.eval(_CLAIM_CRON_SLOT_LUA, 1, lock_key, slot, slot + 60, _CRON_LOCK_EXPIRY)
        return bool(claimed)

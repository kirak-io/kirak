# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Redis-backed generational cache for CRUD reads.

Key scheme:
    kirak:cache:gen:{model_name}                                  -> integer, INCR'd on invalidation
    kirak:cache:q:{model_name}:{generation}:{sha256(sql+params)}  -> cached response JSON, TTL-bound

Invalidation is generational: INCR bumps a per-model counter, which makes
every previously-cached entry for that model unreachable (the key includes
the generation), and those entries simply expire on their own TTL. No
SCAN/KEYS pattern-delete, which is the usual way naive Redis cache
invalidation becomes an incident on a busy keyspace.

Fail-open throughout, mirroring redis_rate_limit.py / crud_rate_limit.py: any
Redis failure logs a warning and is treated as a cache miss / no-op, never
raised to the caller.
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Any, Dict, Optional, Tuple

from .redis_client import get_redis_client
from .redis_keys import redis_key
from ...middleware.request_context import get_request_id

logger = logging.getLogger("kirak.query_cache")

# Attribute name used to stash pending GraphQL-mutation invalidations on a
# shared, not-yet-committed connection object. See queue_invalidation /
# flush_pending_invalidations.
_PENDING_ATTR = "_kirak_pending_cache_invalidations"

# Per-request cache hit/miss/error status, consumed by monitoring's after_<op>
# hook (kirak/monitoring/hooks.py) to annotate the request-steps waterfall.
#
# A plain dict keyed by request_id, not a ContextVar: get_cached() runs
# directly inside _fetch/_search/_count/_exists, which dispatch() awaits
# directly in its own task/context (no asyncio.wait_for wrapping) - but the
# after_<op> hook that needs to read this status IS wrapped in its own task
# by run_hooks()'s asyncio.wait_for(). A ContextVar mutation made inside the
# dispatch()-task is visible to a task created *afterward* (task creation
# copies the current context), so the forward direction alone would work -
# but the reverse (after_hook clearing it back out) would only clear its own
# copy, never dispatch()'s original, leaking a stale value into whatever
# operation runs next in that same task. A plain dict is a shared object
# reference regardless of which task touches it, side-stepping that
# entirely - the exact same reasoning hooks.py's own _step_starts dict is
# built on for timing.
_cache_status: Dict[Optional[str], Tuple[str, float]] = {}
_CACHE_STATUS_STALE_SECONDS = 60.0


def _record_cache_status(status: str) -> None:
    """Best-effort; never raises, never blocks a cache operation on
    monitoring being installed or even imported. Opportunistically purges
    entries nothing ever consumed (e.g. monitoring not enabled) so this dict
    can't grow unbounded - mirrors hooks.py's _purge_stale_entries."""
    now = time.monotonic()
    _cache_status[get_request_id()] = (status, now)
    stale = [k for k, (_, ts) in _cache_status.items() if now - ts > _CACHE_STATUS_STALE_SECONDS]
    for k in stale:
        _cache_status.pop(k, None)


def consume_cache_status() -> Optional[str]:
    """Read and clear the most recent cache status ("hit"/"miss"/"error") for
    the in-flight request - None if no cache check happened for this
    operation (caching disabled for the model, or a write operation that
    never calls get_cached at all). Call once, from monitoring's after_<op>
    hook, immediately after the operation function returns."""
    entry = _cache_status.pop(get_request_id(), None)
    return entry[0] if entry else None


def _generation_key(model_name: str) -> str:
    return redis_key("cache", "gen", model_name)


def _entry_key(model_name: str, generation: int, sql: str, params: tuple) -> str:
    digest = hashlib.sha256(f"{sql}|{params!r}".encode("utf-8")).hexdigest()
    return redis_key("cache", "q", model_name, generation, digest)


async def get_cached(model_name: str, sql: str, params: tuple) -> Optional[dict]:
    """Redis GET keyed by (model generation, hash(sql, params)). None on miss
    or on any Redis failure (fail-open). Records "hit"/"miss"/"error" for
    monitoring's request-steps waterfall - see consume_cache_status()."""
    try:
        client = await get_redis_client()
        if client is None:
            _record_cache_status("miss")
            return None
        generation = int(await client.get(_generation_key(model_name)) or 0)
        key = _entry_key(model_name, generation, sql, params)
        raw = await client.get(key)
        if raw is None:
            _record_cache_status("miss")
            logger.debug("[QUERY_CACHE] MISS %s gen=%s key=%s", model_name, generation, key)
            return None
        _record_cache_status("hit")
        logger.debug("[QUERY_CACHE] HIT %s gen=%s key=%s", model_name, generation, key)
        return json.loads(raw)
    except Exception as exc:
        _record_cache_status("error")
        logger.warning("[QUERY_CACHE] get failed for %s (fail-open): %s", model_name, exc)
        return None


async def set_cached(model_name: str, sql: str, params: tuple, response: dict, ttl: int) -> None:
    """Redis SET EX. Best-effort - failures are logged and swallowed."""
    try:
        client = await get_redis_client()
        if client is None:
            return
        generation = int(await client.get(_generation_key(model_name)) or 0)
        key = _entry_key(model_name, generation, sql, params)
        await client.set(key, json.dumps(response), ex=ttl)
        logger.debug("[QUERY_CACHE] SET %s gen=%s ttl=%ss key=%s", model_name, generation, ttl, key)
    except Exception as exc:
        logger.warning("[QUERY_CACHE] set failed for %s (fail-open): %s", model_name, exc)


async def invalidate_model(model_name: str) -> None:
    """INCR kirak:cache:gen:{model_name}. Best-effort - failures are logged and
    swallowed (a failed invalidation fails open toward "may serve one stale
    TTL window", consistent with this framework's existing Redis fail-open
    policy).

    Call directly only when the caller knows the write is already durable
    (REST, conn=None). For a write made on a shared, not-yet-committed
    connection (GraphQL), use queue_invalidation / flush_pending_invalidations
    instead: invalidating before the commit would let a reader cache the old
    rows again."""
    try:
        client = await get_redis_client()
        if client is None:
            return
        new_generation = await client.incr(_generation_key(model_name))
        logger.debug("[QUERY_CACHE] INVALIDATE %s -> gen=%s", model_name, new_generation)
    except Exception as exc:
        logger.warning("[QUERY_CACHE] invalidate failed for %s (fail-open): %s", model_name, exc)


async def invalidate_after_write(kirak: Any, conn: Any, model_name: str) -> None:
    """Call once, from each of the six mutation operation functions, right
    before a successful return - never on an exception path, since raising
    already means no commit happened.

    No-ops when caching isn't actually enabled for this model - there is
    nothing to invalidate, and INCRing a generation counter no read path will
    ever check is wasted Redis traffic on every write, for every model, the
    moment KIRAK_REDIS_URL is set, regardless of whether caching itself was
    ever opted into.

    Otherwise decides what "invalidate" means from the same conn parameter the
    calling function already received: conn is None means REST called it
    directly (autocommit, the write is already durable) so invalidate
    immediately; conn is not None means GraphQL injected a shared,
    not-yet-committed connection, so defer via queue_invalidation instead."""
    if resolve_cache_config(kirak, model_name) is None:
        return
    if conn is None:
        await invalidate_model(model_name)
    else:
        queue_invalidation(conn, model_name)


def queue_invalidation(conn: Any, model_name: str) -> None:
    """Defer invalidation instead of INCRing immediately, because conn's
    owning transaction has not committed yet (conn is the connection GraphQL
    injected into a mutation operation function - see db_conn.py). Records
    model_name into a set attached to conn itself as a plain instance
    attribute - safe because UnifiedConnection and its Postgres/MySQL
    subclasses (database/base.py, database/drivers/*.py) declare no
    __slots__. Never touches Redis; cannot fail."""
    pending = getattr(conn, _PENDING_ATTR, None)
    if pending is None:
        pending = set()
        setattr(conn, _PENDING_ATTR, pending)
    pending.add(model_name)


async def flush_pending_invalidations(conn: Any) -> None:
    """Call once, after conn's owning transaction has committed successfully -
    never on rollback. INCRs kirak:cache:gen:{model_name} (via
    invalidate_model) for every model queued against conn by
    queue_invalidation, deduplicated (a set), then clears it. A GraphQL
    mutation document that writes the same model twice still costs one
    INCR, not two."""
    pending = getattr(conn, _PENDING_ATTR, None)
    if not pending:
        return
    for model_name in pending:
        await invalidate_model(model_name)
    pending.clear()


def resolve_cache_config(kirak: Any, model_name: str) -> Optional[dict]:
    """Resolve the effective cache config for model_name: per-model override
    falling back to kirak.manifest.cache. Returns None when caching is off
    for this model (either explicitly, or because neither the model nor the
    manifest opted in).

    Mirrors crud_rate_limit's model-config-with-manifest-fallback shape, but
    intentionally has no operation parameter - the "cache" block is
    flat/model-level only, no per-operation sub-config."""
    model_config = kirak.models.get(model_name, {}) if hasattr(kirak, "models") else {}
    raw = model_config.get("cache")

    try:
        manifest_cache = kirak.manifest.cache
    except Exception:
        manifest_cache = None

    if raw is None:
        if manifest_cache is None or not manifest_cache.enabled:
            return None
        return {"enabled": True, "ttl_seconds": manifest_cache.default_ttl_seconds}

    if not raw.get("enabled", True):
        return None

    default_ttl = manifest_cache.default_ttl_seconds if manifest_cache is not None else 60
    return {"enabled": True, "ttl_seconds": int(raw.get("ttl_seconds", default_ttl))}

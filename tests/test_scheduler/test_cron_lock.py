# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Tests for try_acquire_cron_lock across QueueBackend implementations."""
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from kirak.scheduler.backends.base import QueueBackend
from kirak.scheduler.backends.database import DatabaseBackend

SLOT = 1_790_000_040  # a minute boundary


# ---------------------------------------------------------------------------
# Helpers -- mirrors the pattern in test_database_backend.py
# ---------------------------------------------------------------------------


def _make_dialect(name="mysql"):
    dialect = MagicMock()
    dialect.name = name
    dialect.placeholder.side_effect = lambda i: "%s" if name == "mysql" else f"${i + 1}"
    return dialect


def _make_cursor(rowcount=0):
    cur = AsyncMock()
    cur.rowcount = rowcount
    cur.__aenter__ = AsyncMock(return_value=cur)
    cur.__aexit__ = AsyncMock(return_value=None)
    return cur


def _make_conn(*cursors):
    """Return a conn whose cursor() yields each cursor in sequence."""
    conn = AsyncMock()
    conn.cursor = MagicMock(side_effect=list(cursors))
    conn.__aenter__ = AsyncMock(return_value=conn)
    conn.__aexit__ = AsyncMock(return_value=None)
    return conn


def _make_backend(dialect_name="mysql", update_rowcount=0, insert_rowcount=0):
    dialect = _make_dialect(dialect_name)
    update_cur = _make_cursor(rowcount=update_rowcount)
    insert_cur = _make_cursor(rowcount=insert_rowcount)
    conn = _make_conn(update_cur, insert_cur)
    pool = MagicMock()
    pool.dialect = dialect
    pool.acquire = MagicMock(return_value=conn)
    scheduler = SimpleNamespace(
        db=pool,
        config=SimpleNamespace(poll_interval=1, job_timeout=3600),
    )
    backend = DatabaseBackend({}, scheduler)
    backend._dialect = dialect
    return backend, update_cur, insert_cur


# ---------------------------------------------------------------------------
# Base class contract
# ---------------------------------------------------------------------------


class TestBaseClassAlwaysReturnsTrue:
    """The no-op default must always return True (single-instance safe)."""

    @pytest.mark.asyncio
    async def test_base_returns_true(self):
        # Use a minimal concrete subclass to avoid abstractmethod errors
        class _Minimal(QueueBackend):
            async def connect(self): pass
            async def disconnect(self): pass
            async def enqueue(self, *a, **kw): pass
            async def dequeue(self, queue): return None
            async def ack(self, job_id): pass
            async def nack(self, job_id, error, retry_at): pass
            async def reset_stale(self, queue="default"): return 0
            async def start_consuming(self, queue, handler): pass

        backend = _Minimal({}, SimpleNamespace(config=SimpleNamespace(job_timeout=60)))
        assert await backend.try_acquire_cron_lock("any_cron", slot=SLOT) is True
        assert await backend.try_acquire_cron_lock("any_cron", slot=SLOT) is True


# ---------------------------------------------------------------------------
# DatabaseBackend -- INSERT path (first-ever lock for this cron name)
# ---------------------------------------------------------------------------


class TestDatabaseBackendInsertPath:
    """No existing row: UPDATE matches nothing, INSERT wins the unique constraint."""

    @pytest.mark.asyncio
    async def test_mysql_acquires_via_insert(self):
        backend, update_cur, insert_cur = _make_backend(
            dialect_name="mysql", update_rowcount=0, insert_rowcount=1
        )
        result = await backend.try_acquire_cron_lock("morning_digest", slot=SLOT)
        assert result is True
        update_cur.execute.assert_awaited_once()
        insert_cur.execute.assert_awaited_once()
        # Verify INSERT IGNORE syntax
        sql = insert_cur.execute.call_args[0][0]
        assert "INSERT IGNORE" in sql
        assert "scheduler_cron_locks" in sql

    @pytest.mark.asyncio
    async def test_postgres_acquires_via_insert(self):
        backend, update_cur, _ = _make_backend(
            dialect_name="postgresql", update_rowcount=1, insert_rowcount=1
        )
        result = await backend.try_acquire_cron_lock("morning_digest", slot=SLOT)
        assert result is True
        update_cur.execute.assert_awaited_once()
        sql = update_cur.execute.call_args[0][0]
        assert "ON CONFLICT" in sql
        assert "DO UPDATE" in sql
        assert "DO NOTHING" not in sql


# ---------------------------------------------------------------------------
# DatabaseBackend -- UPDATE path (renew expired lock)
# ---------------------------------------------------------------------------


class TestDatabaseBackendUpdatePath:
    """Expired lock row exists: UPDATE renews it; INSERT is skipped."""

    @pytest.mark.asyncio
    async def test_mysql_acquires_via_update(self):
        backend, update_cur, insert_cur = _make_backend(
            dialect_name="mysql", update_rowcount=1, insert_rowcount=0
        )
        result = await backend.try_acquire_cron_lock("daily_report", slot=SLOT)
        assert result is True
        update_cur.execute.assert_awaited_once()
        # INSERT must not be attempted when UPDATE already succeeded
        insert_cur.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_postgres_acquires_via_update(self):
        backend, update_cur, insert_cur = _make_backend(
            dialect_name="postgresql", update_rowcount=1, insert_rowcount=0
        )
        result = await backend.try_acquire_cron_lock("daily_report", slot=SLOT)
        assert result is True
        insert_cur.execute.assert_not_awaited()


# ---------------------------------------------------------------------------
# DatabaseBackend -- lock held by another instance
# ---------------------------------------------------------------------------


class TestDatabaseBackendLockHeld:
    """Another instance holds a valid (unexpired) lock: both UPDATE and INSERT return 0."""

    @pytest.mark.asyncio
    async def test_mysql_returns_false_when_locked(self):
        backend, update_cur, insert_cur = _make_backend(
            dialect_name="mysql", update_rowcount=0, insert_rowcount=0
        )
        result = await backend.try_acquire_cron_lock("hourly_sync", slot=SLOT)
        assert result is False

    @pytest.mark.asyncio
    async def test_postgres_returns_false_when_locked(self):
        backend, update_cur, insert_cur = _make_backend(
            dialect_name="postgresql", update_rowcount=0, insert_rowcount=0
        )
        result = await backend.try_acquire_cron_lock("hourly_sync", slot=SLOT)
        assert result is False


# ---------------------------------------------------------------------------
# SQL shape checks
# ---------------------------------------------------------------------------


class TestDatabaseBackendSqlShape:
    """The row holds the end of the last claimed minute; a claim needs an earlier one (before,
    the lock was taken for 55 s from now, so an instance ticking 55-60 s later fired the same
    minute again)."""

    @pytest.mark.asyncio
    async def test_update_claims_only_a_later_minute(self):
        backend, update_cur, _ = _make_backend(update_rowcount=1)
        await backend.try_acquire_cron_lock("check_sql", slot=SLOT)
        sql, params = update_cur.execute.call_args[0]
        assert "locked_until <=" in sql
        assert params == (SLOT + 60, "check_sql", SLOT)

    @pytest.mark.asyncio
    async def test_insert_records_the_end_of_the_claimed_minute(self):
        backend, update_cur, insert_cur = _make_backend(update_rowcount=0, insert_rowcount=1)
        await backend.try_acquire_cron_lock("ttl_test", slot=SLOT)
        _, params = insert_cur.execute.call_args[0]
        assert params == ("ttl_test", SLOT + 60)


# ---------------------------------------------------------------------------
# Redis backend: the claim script, run by fakeredis
# ---------------------------------------------------------------------------


def _redis_backend():
    fakeredis = pytest.importorskip("fakeredis")
    from kirak.scheduler.backends.redis import RedisBackend

    backend = object.__new__(RedisBackend)
    backend.config = {"name": "redis"}
    backend._client = fakeredis.FakeAsyncRedis()
    return backend


class TestRedisBackendClaims:
    @pytest.mark.asyncio
    async def test_a_minute_is_claimed_once(self):
        first, second = _redis_backend(), _redis_backend()
        second._client = first._client  # two instances, one Redis
        assert await first.try_acquire_cron_lock("redis_cron", slot=SLOT) is True
        assert await second.try_acquire_cron_lock("redis_cron", slot=SLOT) is False

    @pytest.mark.asyncio
    async def test_the_next_minute_can_be_claimed_at_once(self):
        backend = _redis_backend()
        assert await backend.try_acquire_cron_lock("redis_cron", slot=SLOT) is True
        assert await backend.try_acquire_cron_lock("redis_cron", slot=SLOT + 60) is True

    @pytest.mark.asyncio
    async def test_an_earlier_minute_than_the_last_claim_is_refused(self):
        backend = _redis_backend()
        assert await backend.try_acquire_cron_lock("redis_cron", slot=SLOT + 60) is True
        assert await backend.try_acquire_cron_lock("redis_cron", slot=SLOT) is False

    @pytest.mark.asyncio
    async def test_a_lock_left_by_the_old_version_does_not_block(self):
        backend = _redis_backend()
        await backend._client.set("kirak:cron:lock:redis_cron", "1", ex=55)
        assert await backend.try_acquire_cron_lock("redis_cron", slot=SLOT) is True

    @pytest.mark.asyncio
    async def test_the_key_expires(self):
        backend = _redis_backend()
        await backend.try_acquire_cron_lock("redis_cron", slot=SLOT)
        assert 0 < await backend._client.ttl("kirak:cron:lock:redis_cron") <= 24 * 3600

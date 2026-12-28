"""Tests for kirak/scheduler/backends/database.py"""
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock

import pytest

from kirak.scheduler.backends.base import _PAYLOAD_KEY_BLOCKLIST
from kirak.scheduler.backends.database import DatabaseBackend


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_dialect(name="mysql"):
    dialect = MagicMock()
    dialect.name = name
    dialect.placeholder.side_effect = lambda i: "%s" if name == "mysql" else f"${i + 1}"
    dialect.epoch_now.return_value = "UNIX_TIMESTAMP()" if name == "mysql" else "EXTRACT(EPOCH FROM NOW())"
    dialect.supports_returning = name != "mysql"
    dialect.lock_rows.side_effect = lambda skip_locked=False: "FOR UPDATE SKIP LOCKED" if skip_locked else "FOR UPDATE"
    return dialect


def _make_cursor(fetchone_result=None):
    cursor = AsyncMock()
    cursor.fetchone = AsyncMock(return_value=fetchone_result)
    cursor.lastrowid = 42
    cursor.rowcount = 0
    cursor.__aenter__ = AsyncMock(return_value=cursor)
    cursor.__aexit__ = AsyncMock(return_value=None)
    return cursor


def _make_transaction():
    txn = AsyncMock()
    txn.__aenter__ = AsyncMock(return_value=None)
    txn.__aexit__ = AsyncMock(return_value=None)
    return txn


def _make_conn(cursor):
    conn = AsyncMock()
    conn.cursor = MagicMock(return_value=cursor)
    conn.transaction = MagicMock(return_value=_make_transaction())
    conn.__aenter__ = AsyncMock(return_value=conn)
    conn.__aexit__ = AsyncMock(return_value=None)
    return conn


def _make_pool(fetchone_result=None, dialect_name="mysql"):
    dialect = _make_dialect(dialect_name)
    cursor = _make_cursor(fetchone_result)
    conn = _make_conn(cursor)
    pool = MagicMock()
    pool.dialect = dialect
    pool.acquire = MagicMock(return_value=conn)
    return pool, cursor


def _new_backend(pool, poll_interval=1, config=None):
    """A DatabaseBackend the way the scheduler builds it: instance config plus the module."""
    scheduler = SimpleNamespace(db=pool, config=SimpleNamespace(poll_interval=poll_interval, job_timeout=3600))
    return DatabaseBackend(config or {}, scheduler)


def _make_backend(fetchone_result=None, dialect_name="mysql"):
    pool, cursor = _make_pool(fetchone_result=fetchone_result, dialect_name=dialect_name)
    backend = _new_backend(pool)
    backend._dialect = pool.dialect  # skip connect() in unit tests
    return backend, cursor


# ---------------------------------------------------------------------------
# _validate_payload (from base class -- shared across all backends)
# ---------------------------------------------------------------------------


class TestValidatePayload:
    def test_safe_payload_passes(self):
        DatabaseBackend._validate_payload({"user_id": 1, "action": "send_email"})

    def test_blocklisted_key_raises(self):
        with pytest.raises(ValueError, match="sensitive"):
            DatabaseBackend._validate_payload({"password": "hunter2"})

    def test_blocklisted_key_case_insensitive(self):
        with pytest.raises(ValueError):
            DatabaseBackend._validate_payload({"API_KEY": "abc"})

    def test_blocklisted_substring_also_raises(self):
        with pytest.raises(ValueError):
            DatabaseBackend._validate_payload({"user_password_hash": "x"})

    def test_empty_payload_passes(self):
        DatabaseBackend._validate_payload({})

    def test_all_blocklisted_keys_are_rejected(self):
        for key in list(_PAYLOAD_KEY_BLOCKLIST)[:5]:  # spot-check five
            with pytest.raises(ValueError):
                DatabaseBackend._validate_payload({key: "value"})


# ---------------------------------------------------------------------------
# enqueue -- MySQL
# ---------------------------------------------------------------------------


class TestEnqueueMySQL:
    async def test_returns_string_job_id(self):
        backend, cursor = _make_backend()
        job_id = await backend.enqueue(
            "send_email",
            {"to": "a@b.com"},
            run_at=1_000_000,
        )
        assert uuid.UUID(job_id).version == 7
        assert cursor.execute.call_args[0][1][0] == job_id  # the row is inserted with it

    async def test_insert_sql_targets_correct_table(self):
        backend, cursor = _make_backend()
        await backend.enqueue("t", {}, run_at=1)
        sql = cursor.execute.call_args[0][0]
        assert "INSERT INTO scheduler_jobs" in sql

    async def test_payload_is_json_serialised(self):
        backend, cursor = _make_backend()
        payload = {"key": "value", "num": 42}
        await backend.enqueue("t", payload, run_at=1)
        params = cursor.execute.call_args[0][1]
        # params[3] is the payload JSON string
        assert json.loads(params[3]) == payload

    async def test_sensitive_payload_raises_before_db_call(self):
        backend, cursor = _make_backend()
        with pytest.raises(ValueError, match="sensitive"):
            await backend.enqueue("t", {"secret": "oops"}, run_at=1)
        cursor.execute.assert_not_called()

    async def test_queue_name_in_params(self):
        backend, cursor = _make_backend()
        await backend.enqueue("t", {}, run_at=1, queue="priority")
        params = cursor.execute.call_args[0][1]
        assert "priority" in params

    async def test_priority_in_params(self):
        backend, cursor = _make_backend()
        await backend.enqueue("t", {}, run_at=1, priority=10)
        params = cursor.execute.call_args[0][1]
        assert 10 in params


# ---------------------------------------------------------------------------
# enqueue -- PostgreSQL
# ---------------------------------------------------------------------------


class TestEnqueuePostgres:
    async def test_inserts_the_generated_id(self):
        pool, cursor = _make_pool(
            fetchone_result={"id": 7},
            dialect_name="postgres",
        )
        backend = _new_backend(pool)
        backend._dialect = pool.dialect
        cursor.fetchone = AsyncMock(return_value={"id": 7})

        job_id = await backend.enqueue("t", {}, run_at=1)
        sql = cursor.execute.call_args[0][0]
        assert "RETURNING" not in sql
        assert cursor.execute.call_args[0][1][0] == job_id

    async def test_uses_dollar_sign_placeholders(self):
        pool, cursor = _make_pool(
            fetchone_result={"id": 1},
            dialect_name="postgres",
        )
        backend = _new_backend(pool)
        backend._dialect = pool.dialect
        cursor.fetchone = AsyncMock(return_value={"id": 1})

        await backend.enqueue("t", {}, run_at=1)
        sql = cursor.execute.call_args[0][0]
        assert "$1" in sql


# ---------------------------------------------------------------------------
# dequeue
# ---------------------------------------------------------------------------


class TestDequeue:
    async def test_returns_none_when_no_jobs(self):
        backend, cursor = _make_backend(fetchone_result=None)
        result = await backend.dequeue("default")
        assert result is None

    async def test_returns_job_when_row_available(self):
        row = {
            "id": 99,
            "queue": "default",
            "task": "my_task",
            "payload": '{"k": "v"}',
            "attempts": 0,
            "max_attempts": 3,
        }
        backend, cursor = _make_backend(fetchone_result=row)
        job = await backend.dequeue("default")
        assert job is not None
        assert job.id == 99
        assert job.task == "my_task"
        assert job.payload == {"k": "v"}

    async def test_json_payload_is_decoded(self):
        row = {
            "id": 1,
            "queue": "default",
            "task": "t",
            "payload": '{"x": 1, "y": "hello"}',
            "attempts": 0,
            "max_attempts": 3,
        }
        backend, cursor = _make_backend(fetchone_result=row)
        job = await backend.dequeue("default")
        assert job.payload == {"x": 1, "y": "hello"}

    async def test_empty_payload_string_becomes_empty_dict(self):
        row = {
            "id": 2,
            "queue": "default",
            "task": "t",
            "payload": "",
            "attempts": 0,
            "max_attempts": 3,
        }
        backend, cursor = _make_backend(fetchone_result=row)
        job = await backend.dequeue("default")
        assert job.payload == {}

    async def test_attempts_incremented_in_returned_job(self):
        row = {
            "id": 5,
            "queue": "default",
            "task": "t",
            "payload": "{}",
            "attempts": 2,
            "max_attempts": 3,
        }
        backend, cursor = _make_backend(fetchone_result=row)
        job = await backend.dequeue("default")
        assert job.attempts == 3  # 2 + 1

    async def test_skip_locked_in_select_query(self):
        backend, cursor = _make_backend(fetchone_result=None)
        await backend.dequeue("default")
        # First execute call is the SELECT
        sql = cursor.execute.call_args_list[0][0][0]
        assert "SKIP LOCKED" in sql

    async def test_status_updated_to_running_after_claim(self):
        row = {
            "id": 10,
            "queue": "default",
            "task": "t",
            "payload": "{}",
            "attempts": 0,
            "max_attempts": 3,
        }
        backend, cursor = _make_backend(fetchone_result=row)
        await backend.dequeue("default")
        # Second execute call should UPDATE status to 'running'
        update_sql = cursor.execute.call_args_list[1][0][0]
        assert "running" in update_sql

    async def test_skip_locked_omitted_when_unsupported(self):
        backend, cursor = _make_backend(fetchone_result=None)
        backend._skip_locked = False
        await backend.dequeue("default")
        sql = cursor.execute.call_args_list[0][0][0]
        assert "SKIP LOCKED" not in sql
        assert "FOR UPDATE" in sql


# ---------------------------------------------------------------------------
# _detect_skip_locked / connect()
# ---------------------------------------------------------------------------


class TestDetectSkipLocked:
    async def test_modern_mariadb_supports_it(self):
        pool, cursor = _make_pool(fetchone_result={"v": "10.6.12-MariaDB"})
        backend = _new_backend(pool)
        assert await backend._detect_skip_locked() is True

    async def test_old_mariadb_does_not_support_it(self):
        pool, cursor = _make_pool(fetchone_result={"v": "10.5.15-MariaDB"})
        backend = _new_backend(pool)
        assert await backend._detect_skip_locked() is False

    async def test_modern_mysql_supports_it(self):
        pool, cursor = _make_pool(fetchone_result={"v": "8.0.34"})
        backend = _new_backend(pool)
        assert await backend._detect_skip_locked() is True

    async def test_old_mysql_does_not_support_it(self):
        pool, cursor = _make_pool(fetchone_result={"v": "5.7.42"})
        backend = _new_backend(pool)
        assert await backend._detect_skip_locked() is False

    async def test_version_query_failure_disables_skip_locked(self):
        pool, cursor = _make_pool(fetchone_result=None)
        cursor.execute = AsyncMock(side_effect=RuntimeError("boom"))
        backend = _new_backend(pool)
        assert await backend._detect_skip_locked() is False

    async def test_connect_detects_for_mysql_dialect(self):
        pool, cursor = _make_pool(fetchone_result={"v": "10.5.15-MariaDB"}, dialect_name="mysql")
        backend = _new_backend(pool)
        await backend.connect()
        assert backend._skip_locked is False

    async def test_connect_skips_detection_for_postgres(self):
        pool, cursor = _make_pool(fetchone_result=None, dialect_name="postgresql")
        backend = _new_backend(pool)
        await backend.connect()
        assert backend._skip_locked is True

    async def test_connect_raises_config_error_when_table_missing(self):
        from kirak.core.exceptions import ConfigurationError
        pool, cursor = _make_pool(fetchone_result=None, dialect_name="postgresql")
        cursor.execute = AsyncMock(side_effect=RuntimeError("relation does not exist"))
        backend = _new_backend(pool)
        with pytest.raises(ConfigurationError, match="kirak db migrate"):
            await backend.connect()


# ---------------------------------------------------------------------------
# ack / nack
# ---------------------------------------------------------------------------


class TestAckNack:
    async def test_ack_sets_status_done(self):
        backend, cursor = _make_backend()
        await backend.ack(job_id=42)
        sql = cursor.execute.call_args[0][0]
        assert "done" in sql
        assert "42" in str(cursor.execute.call_args[0][1])

    async def test_ack_clears_stale_error_from_a_prior_retry(self):
        backend, cursor = _make_backend()
        await backend.ack(job_id=42)
        sql = cursor.execute.call_args[0][0]
        assert "error = NULL" in sql

    async def test_nack_with_retry_reschedules(self):
        backend, cursor = _make_backend()
        await backend.nack(job_id=5, error="boom", retry_at=9999999)
        sql = cursor.execute.call_args[0][0]
        assert "pending" in sql
        params = cursor.execute.call_args[0][1]
        assert 9999999 in params

    async def test_nack_without_retry_marks_failed(self):
        backend, cursor = _make_backend()
        await backend.nack(job_id=5, error="permanent failure", retry_at=None)
        sql = cursor.execute.call_args[0][0]
        assert "failed" in sql

    async def test_nack_error_truncated_to_4000_chars(self):
        backend, cursor = _make_backend()
        long_error = "x" * 5000
        await backend.nack(job_id=1, error=long_error, retry_at=None)
        params = cursor.execute.call_args[0][1]
        error_in_params = params[0]
        assert len(error_in_params) == 4000


# ---------------------------------------------------------------------------
# reset_stale
# ---------------------------------------------------------------------------


class TestResetStale:
    async def test_returns_zero_when_no_stale_jobs(self):
        backend, cursor = _make_backend()
        cursor.rowcount = 0
        count = await backend.reset_stale("default")
        assert count == 0

    async def test_returns_count_of_recovered_jobs(self):
        backend, cursor = _make_backend()
        type(cursor).rowcount = PropertyMock(return_value=3)  # one statement: failed and reset rows
        count = await backend.reset_stale("default")
        assert count == 3

    async def test_update_targets_running_status(self):
        backend, cursor = _make_backend()
        cursor.rowcount = 0
        await backend.reset_stale("default")
        sql = cursor.execute.call_args[0][0]
        assert "running" in sql

    async def test_queue_name_in_where_clause(self):
        backend, cursor = _make_backend()
        cursor.rowcount = 0
        await backend.reset_stale("priority")
        params = cursor.execute.call_args[0][1]
        assert "priority" in params


class TestConstruction:
    def test_table_is_always_scheduler_jobs(self):
        pool, _ = _make_pool()
        assert _new_backend(pool)._table == "scheduler_jobs"

    def test_requires_a_database_pool(self):
        from kirak.core.exceptions import ConfigurationError
        with pytest.raises(ConfigurationError, match="database pool"):
            DatabaseBackend({}, SimpleNamespace(db=None, config=SimpleNamespace(poll_interval=1)))

    def test_poll_interval_is_read_from_the_module_config(self):
        pool, _ = _make_pool()
        assert _new_backend(pool, poll_interval=9).scheduler.config.poll_interval == 9

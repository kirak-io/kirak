# SPDX-License-Identifier: Apache-2.0
"""Tests for kirak/monitoring/storage.py -- schema, inserts, retention, queries."""

import sys

import pytest


@pytest.fixture
async def storage(tmp_path):
    from kirak.monitoring.storage import MonitoringStorage

    s = MonitoringStorage(str(tmp_path / "metrics.db"))
    await s.connect()
    yield s
    await s.close()


class TestConnect:
    async def test_raises_helpful_error_without_aiosqlite(self, tmp_path, monkeypatch):
        monkeypatch.setitem(sys.modules, "aiosqlite", None)
        from kirak.monitoring.storage import MonitoringStorage

        s = MonitoringStorage(str(tmp_path / "metrics.db"))
        with pytest.raises(ImportError, match="pip install kirak\\[monitoring\\]"):
            await s.connect()

    async def test_creates_missing_directory(self, tmp_path):
        from kirak.monitoring.storage import MonitoringStorage

        db_path = tmp_path / "nested" / "dir" / "metrics.db"
        s = MonitoringStorage(str(db_path))
        await s.connect()
        try:
            assert db_path.exists()
        finally:
            await s.close()

    async def test_corrupt_store_is_moved_aside_and_a_new_one_created(self, tmp_path, caplog):
        """A metrics.db that is not SQLite (disk fault, bad copy, partial restore) must not
        stop the app starting: keep it for inspection, log, and start an empty store."""
        from kirak.monitoring.storage import MonitoringStorage

        db_path = tmp_path / "metrics.db"
        junk = b"not a sqlite file " * 500
        db_path.write_bytes(junk)
        (tmp_path / "metrics.db-wal").write_bytes(b"stale wal")

        s = MonitoringStorage(str(db_path))
        with caplog.at_level("ERROR", logger="kirak.monitoring.storage"):
            await s.connect()
        try:
            await s.insert_requests([{
                "request_id": "r1", "method": "GET", "route": "/x", "path": "/x",
                "status_code": 200, "duration_ms": 1.0, "req_bytes": None,
                "resp_bytes": None, "user_id": None, "created_at": 1000.0,
            }])
            assert len(await s._fetch_all("SELECT * FROM http_requests")) == 1
        finally:
            await s.close()

        main_copy = next(p for p in tmp_path.iterdir() if p.name.startswith("metrics.db.corrupt-"))
        assert main_copy.read_bytes() == junk
        # The new store must not inherit the old WAL (SQLite may already have
        # discarded an invalid one; a surviving one is moved aside with the file).
        wal = tmp_path / "metrics.db-wal"
        assert not wal.exists() or wal.read_bytes() != b"stale wal"
        assert "not a valid SQLite database" in caplog.text
        assert main_copy.name in caplog.text

    async def test_unchanged_store_is_not_reopened(self, storage):
        assert await storage.reopen_if_replaced() is False

    async def test_replaced_store_is_reopened(self, storage, caplog):
        """Platform-independent: a different file identity at db_path (deleted and
        recreated, or swapped) must be detected the same way as a deletion."""
        storage._identity = (-1, -1)
        with caplog.at_level("ERROR", logger="kirak.monitoring.storage"):
            assert await storage.reopen_if_replaced() is True
        assert "deleted or replaced" in caplog.text
        assert await storage.reopen_if_replaced() is False  # new identity recorded

    @pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot delete an open file")
    async def test_deleted_store_is_reopened_and_written_again(self, storage):
        """Deleting metrics.db* while running left SQLite writing into the unlinked
        file: everything until restart was lost and /health still said reachable."""
        import os
        import sqlite3

        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(storage.db_path + suffix):
                os.remove(storage.db_path + suffix)

        assert await storage.reopen_if_replaced() is True
        await storage.insert_requests([{
            "request_id": "after", "method": "GET", "route": "/x", "path": "/x",
            "status_code": 200, "duration_ms": 1.0, "req_bytes": None,
            "resp_bytes": None, "user_id": None, "created_at": 1000.0,
        }])
        reader = sqlite3.connect(storage.db_path)  # a fresh reader sees the file on disk
        try:
            rows = reader.execute("SELECT request_id FROM http_requests").fetchall()
        finally:
            reader.close()
        assert rows == [("after",)]

    async def test_unopenable_path_still_fails_startup(self, tmp_path):
        """An OperationalError (here: db_path is a directory) is a setup problem, not a
        damaged file -- it must still fail, and nothing may be renamed."""
        import sqlite3

        from kirak.monitoring.storage import MonitoringStorage

        db_dir = tmp_path / "metrics.db"
        db_dir.mkdir()
        s = MonitoringStorage(str(db_dir))
        with pytest.raises(sqlite3.OperationalError):
            await s.connect()
        assert [p.name for p in tmp_path.iterdir()] == ["metrics.db"]


    async def test_a_store_locked_by_another_worker_is_waited_for(self, tmp_path, monkeypatch):
        """With 2 uvicorn workers, both open a new store at once,
        and the second one's PRAGMA journal_mode = WAL answers "database is locked" at once
        (SQLite does not wait for that switch), so that worker failed to start."""
        import sqlite3

        from kirak.monitoring import storage as storage_module
        from kirak.monitoring.storage import MonitoringStorage

        real_open, calls = MonitoringStorage._open, []

        async def open_locked_twice(self, aiosqlite):
            calls.append(1)
            if len(calls) <= 2:
                await real_open(self, aiosqlite)  # leaves a half-open connection to close
                raise sqlite3.OperationalError("database is locked")
            await real_open(self, aiosqlite)

        monkeypatch.setattr(MonitoringStorage, "_open", open_locked_twice)
        monkeypatch.setattr(storage_module, "LOCKED_RETRY_SECONDS", 0)
        s = MonitoringStorage(str(tmp_path / "metrics.db"))
        try:
            await s.connect()
            assert len(calls) == 3 and await s.ping()
        finally:
            await s.close()

    async def test_a_lock_that_never_clears_still_fails_startup(self, tmp_path, monkeypatch):
        import sqlite3

        from kirak.monitoring import storage as storage_module
        from kirak.monitoring.storage import MonitoringStorage

        async def always_locked(self, aiosqlite):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(MonitoringStorage, "_open", always_locked)
        monkeypatch.setattr(storage_module, "LOCKED_RETRY_SECONDS", 0)
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            await MonitoringStorage(str(tmp_path / "metrics.db")).connect()

class TestSchema:
    async def test_all_four_tables_created(self, storage):
        rows = await storage._fetch_all(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        )
        names = {row["name"] for row in rows}
        assert {"http_requests", "request_steps", "request_errors", "logs"} <= names

    async def test_indexes_created(self, storage):
        rows = await storage._fetch_all(
            "SELECT name FROM sqlite_master WHERE type = 'index' ORDER BY name"
        )
        names = {row["name"] for row in rows}
        assert "idx_http_requests_created_at" in names
        assert "idx_request_steps_request_id" in names
        assert "idx_request_errors_request_id" in names
        assert "idx_logs_level" in names

    async def test_http_requests_has_path_column(self, storage):
        rows = await storage._fetch_all("PRAGMA table_info(http_requests)")
        assert "path" in {row["name"] for row in rows}

    async def test_request_steps_has_timing_columns(self, storage):
        rows = await storage._fetch_all("PRAGMA table_info(request_steps)")
        names = {row["name"] for row in rows}
        assert "db_duration_ms" in names
        assert "provider_duration_ms" in names


class TestPathColumnMigration:
    async def test_added_to_a_pre_existing_db_missing_it(self, tmp_path):
        """Simulates a metrics.db created before the path column existed --
        connect() must migrate it in rather than erroring on the mismatch."""
        import aiosqlite
        from kirak.monitoring.storage import MonitoringStorage

        db_path = tmp_path / "metrics.db"
        conn = await aiosqlite.connect(str(db_path))
        await conn.execute(
            "CREATE TABLE http_requests (id INTEGER PRIMARY KEY, request_id TEXT, "
            "method TEXT, route TEXT, status_code INTEGER, duration_ms REAL, "
            "req_bytes INTEGER, resp_bytes INTEGER, user_id TEXT, created_at REAL)"
        )
        await conn.commit()
        await conn.close()

        s = MonitoringStorage(str(db_path))
        await s.connect()
        try:
            rows = await s._fetch_all("PRAGMA table_info(http_requests)")
            assert "path" in {row["name"] for row in rows}
        finally:
            await s.close()


class TestTimingColumnsMigration:
    async def test_added_to_a_pre_existing_db_missing_them(self, tmp_path):
        """Simulates a metrics.db created before db_duration_ms/
        provider_duration_ms existed -- connect() must migrate both in."""
        import aiosqlite
        from kirak.monitoring.storage import MonitoringStorage

        db_path = tmp_path / "metrics.db"
        conn = await aiosqlite.connect(str(db_path))
        await conn.execute(
            "CREATE TABLE request_steps (id INTEGER PRIMARY KEY, request_id TEXT, "
            "module TEXT, step TEXT, duration_ms REAL, status TEXT, "
            "cache_status TEXT, created_at REAL)"
        )
        await conn.commit()
        await conn.close()

        s = MonitoringStorage(str(db_path))
        await s.connect()
        try:
            rows = await s._fetch_all("PRAGMA table_info(request_steps)")
            names = {row["name"] for row in rows}
            assert "db_duration_ms" in names
            assert "provider_duration_ms" in names
        finally:
            await s.close()


class TestBatchInsert:
    async def test_insert_requests(self, storage):
        await storage.insert_requests([{
            "request_id": "r1", "method": "GET", "route": "/users", "path": "/users",
            "status_code": 200, "duration_ms": 12.5, "req_bytes": None,
            "resp_bytes": 340, "user_id": "u1", "created_at": 1000.0,
        }])
        rows = await storage._fetch_all("SELECT * FROM http_requests")
        assert len(rows) == 1
        assert rows[0]["request_id"] == "r1"
        assert rows[0]["resp_bytes"] == 340

    async def test_insert_steps_errors_logs(self, storage):
        await storage.insert_steps([
            {"request_id": "r1", "module": "users", "step": "create",
             "duration_ms": 5.0, "status": "success", "cache_status": None,
             "db_duration_ms": 2.0, "provider_duration_ms": 0.0, "created_at": 1000.0},
        ])
        await storage.insert_errors([
            {"request_id": "r1", "exception": "ValueError", "traceback": "trace",
             "created_at": 1000.0},
        ])
        await storage.insert_logs([
            {"request_id": "r1", "logger": "auth", "level": "WARNING",
             "message": "slow login", "created_at": 1000.0},
        ])

        assert len(await storage._fetch_all("SELECT * FROM request_steps")) == 1
        assert len(await storage._fetch_all("SELECT * FROM request_errors")) == 1
        assert len(await storage._fetch_all("SELECT * FROM logs")) == 1

    async def test_empty_batch_is_a_noop(self, storage):
        await storage.insert_requests([])
        assert await storage._fetch_all("SELECT * FROM http_requests") == []

    async def test_insert_audit_events(self, storage):
        await storage.insert_audit_events([
            {"event_type": "auth.login.failure", "actor_id": None, "actor_email": "a@example.com",
             "ip_address": "127.0.0.1", "user_agent": "curl", "metadata": '{"reason": "x"}',
             "created_at": 1000.0},
        ])
        rows = await storage._fetch_all("SELECT * FROM audit_events")
        assert len(rows) == 1
        assert rows[0]["event_type"] == "auth.login.failure"
        assert rows[0]["actor_email"] == "a@example.com"


class TestRetention:
    async def _seed_requests(self, storage, count):
        await storage.insert_requests([
            {
                "request_id": f"r{i}", "method": "GET", "route": "/x", "path": "/x",
                "status_code": 200, "duration_ms": 1.0, "req_bytes": None,
                "resp_bytes": None, "user_id": None, "created_at": float(i),
            }
            for i in range(count)
        ])

    async def test_delete_older_than_removes_old_rows_across_tables(self, storage):
        await self._seed_requests(storage, 10)
        await storage.insert_steps([
            {"request_id": f"r{i}", "module": "users", "step": "create",
             "duration_ms": 1.0, "status": "success", "cache_status": None,
             "db_duration_ms": 0.0, "provider_duration_ms": 0.0, "created_at": float(i)}
            for i in range(10)
        ])
        await storage.insert_logs([
            {"request_id": f"r{i}", "logger": "crud", "level": "INFO",
             "message": "x", "created_at": float(i)}
            for i in range(10)
        ])

        await storage.delete_older_than(5.0)

        remaining_requests = await storage._fetch_all("SELECT created_at FROM http_requests")
        remaining_steps = await storage._fetch_all("SELECT created_at FROM request_steps")
        remaining_logs = await storage._fetch_all("SELECT created_at FROM logs")
        assert all(row["created_at"] >= 5.0 for row in remaining_requests)
        assert all(row["created_at"] >= 5.0 for row in remaining_steps)
        assert all(row["created_at"] >= 5.0 for row in remaining_logs)
        assert len(remaining_requests) == 5

    async def test_delete_older_than_removes_old_audit_events(self, storage):
        await storage.insert_audit_events([
            {"event_type": "auth.login.success", "actor_id": "1", "actor_email": None,
             "ip_address": None, "user_agent": None, "metadata": None, "created_at": float(i)}
            for i in range(10)
        ])

        await storage.delete_older_than(5.0)

        remaining = await storage._fetch_all("SELECT created_at FROM audit_events")
        assert len(remaining) == 5

    async def test_enforce_size_cap_is_noop_when_under_cap(self, storage):
        await self._seed_requests(storage, 20)
        await storage.enforce_size_cap(max_db_size_mb=1000)
        assert len(await storage._fetch_all("SELECT * FROM http_requests")) == 20

    async def test_enforce_size_cap_deletes_oldest_slice_when_over_cap(self, storage):
        await self._seed_requests(storage, 20)
        await storage.insert_logs([
            {"request_id": f"r{i}", "logger": "crud", "level": "INFO",
             "message": "x", "created_at": float(i)}
            for i in range(20)
        ])

        # max_db_size_mb=0 forces the over-cap branch regardless of actual file size.
        await storage.enforce_size_cap(max_db_size_mb=0)

        remaining_requests = await storage._fetch_all(
            "SELECT created_at FROM http_requests ORDER BY created_at"
        )
        remaining_logs = await storage._fetch_all("SELECT created_at FROM logs")
        # 20 rows * 15% = offset 3 -> the 3 oldest (created_at 0, 1, 2) are dropped.
        assert len(remaining_requests) == 17
        assert remaining_requests[0]["created_at"] == 3.0
        assert all(row["created_at"] >= 3.0 for row in remaining_logs)

    async def test_enforce_size_cap_noop_on_empty_table(self, storage):
        await storage.enforce_size_cap(max_db_size_mb=0)
        assert await storage._fetch_all("SELECT * FROM http_requests") == []

    @staticmethod
    async def _seed_big_logs(storage, count, start=0.0):
        await storage.insert_logs([
            {"request_id": None, "logger": "x", "level": "WARNING",
             "message": "y" * 1000, "created_at": start + i}
            for i in range(count)
        ])

    @staticmethod
    def _on_disk(storage):
        import os
        return sum(os.path.getsize(storage.db_path + s)
                   for s in ("", "-wal", "-shm") if os.path.exists(storage.db_path + s))

    async def test_file_size_counts_the_wal_and_shm(self, storage):
        """Writes sit in metrics.db-wal until a checkpoint; counting only metrics.db
        reported 4 KB for a store holding megabytes."""
        import os

        await self._seed_big_logs(storage, 1000)
        assert os.path.getsize(storage.db_path + "-wal") > 0
        assert storage.file_size_bytes() == self._on_disk(storage)
        assert storage.file_size_bytes() > os.path.getsize(storage.db_path)

    async def test_size_cap_shrinks_the_file(self, storage):
        """Deleting rows alone leaves the file its size, so every run deleted another 15%
        while the size never dropped."""
        await self._seed_big_logs(storage, 3000)
        before = storage.file_size_bytes()

        await storage.enforce_size_cap(max_db_size_mb=1)

        count = (await storage._fetch_one("SELECT COUNT(*) AS n FROM logs"))["n"]
        assert count == 2550  # one 15% step
        assert storage.file_size_bytes() < before * 0.9
        assert storage.file_size_bytes() == self._on_disk(storage)

    async def test_size_cap_reclaims_free_space_before_deleting(self, storage):
        """Free pages left by time-based retention count against the cap until reclaimed;
        reclaiming them must come before deleting more rows."""
        await self._seed_big_logs(storage, 3000)
        await storage.delete_older_than(1500.0)  # half the rows, file size unchanged (~8 MB)
        assert storage.file_size_bytes() > 3 * 1024 * 1024

        await storage.enforce_size_cap(max_db_size_mb=3)  # 1500 rows need ~2.1 MB

        count = (await storage._fetch_one("SELECT COUNT(*) AS n FROM logs"))["n"]
        assert count == 1500  # nothing deleted beyond retention
        assert storage.file_size_bytes() <= 3 * 1024 * 1024

    async def test_size_cap_trims_other_tables_when_http_requests_is_empty(self, storage):
        """The cut-off came from http_requests alone, so a store full of logs (or AI runs)
        was never trimmed."""
        await self._seed_big_logs(storage, 1000)
        await storage.insert_ai_runs([
            {"run_id": f"a{i}", "agent_name": None, "model": "m", "provider": "p",
             "input_tokens": 1, "output_tokens": 1, "total_tokens": 2, "cost_usd": 0.0,
             "duration_ms": 1.0, "turns": 1, "tool_call_count": 0, "status": "completed",
             "error_code": None, "conversation_id": None, "user_id": None, "created_at": float(i),
             "cached_input_tokens": 0, "thinking_tokens": 0, "thinking_cost_usd": None}
            for i in range(1000)
        ])

        await storage.enforce_size_cap(max_db_size_mb=0)

        logs = (await storage._fetch_one("SELECT COUNT(*) AS n FROM logs"))["n"]
        runs = (await storage._fetch_one("SELECT COUNT(*) AS n FROM ai_runs"))["n"]
        # 2000 rows, 15% = 300 oldest by created_at: timestamps 0..149 in both tables.
        assert (logs, runs) == (850, 850)

    async def test_audit_events_have_their_own_cutoff(self, storage):
        await self._seed_requests(storage, 10)
        await storage.insert_audit_events([_audit_event(created_at=float(i)) for i in range(10)])

        await storage.delete_older_than(8.0, audit_cutoff_ts=2.0)

        assert len(await storage._fetch_all("SELECT * FROM http_requests")) == 2
        assert len(await storage._fetch_all("SELECT * FROM audit_events")) == 8

    async def test_size_cap_trims_the_other_tables_before_audit_events(self, storage):
        """Audit events outlive the other records (audit_retention_days): the size cap must
        not take them while other rows can go instead."""
        await self._seed_big_logs(storage, 3000, start=100.0)
        await storage.insert_audit_events([_audit_event(created_at=float(i)) for i in range(100)])
        assert storage.file_size_bytes() > 4 * 1024 * 1024

        await storage.enforce_size_cap(max_db_size_mb=4)  # 2550 log rows need ~3.6 MB

        logs = (await storage._fetch_one("SELECT COUNT(*) AS n FROM logs"))["n"]
        audit = (await storage._fetch_one("SELECT COUNT(*) AS n FROM audit_events"))["n"]
        assert (logs, audit) == (2550, 100)

    async def test_size_cap_trims_audit_events_when_the_rest_was_not_enough(self, storage):
        await storage.insert_audit_events([_audit_event(created_at=float(i)) for i in range(20)])

        await storage.enforce_size_cap(max_db_size_mb=0)

        remaining = await storage._fetch_all("SELECT created_at FROM audit_events ORDER BY created_at")
        assert len(remaining) == 17
        assert remaining[0]["created_at"] == 3.0


def _audit_event(event_type="auth.login.success", created_at=1000.0, **fields):
    return {"event_type": event_type, "actor_id": "1", "actor_email": None, "ip_address": None,
            "user_agent": None, "metadata": None, "created_at": created_at, **fields}


class TestGetAuditEvents:
    async def test_newest_first_within_the_window(self, storage):
        await storage.insert_audit_events([_audit_event(created_at=t) for t in (100.0, 900.0, 950.0)])

        result = await storage.get_audit_events(window_seconds=200, limit=20, now=1000.0)

        assert result["window_seconds"] == 200
        assert [e["created_at"] for e in result["events"]] == [950.0, 900.0]

    async def test_returns_every_field_with_metadata_as_an_object(self, storage):
        await storage.insert_audit_events([_audit_event(
            "auth.login.failure", actor_id=None, actor_email="a@example.com", ip_address="10.0.0.1",
            user_agent="curl", metadata='{"reason": "wrong_password"}',
        )])

        event = (await storage.get_audit_events(window_seconds=60, limit=20, now=1000.0))["events"][0]

        assert event == {
            "event_type": "auth.login.failure", "actor_id": None, "actor_email": "a@example.com",
            "ip_address": "10.0.0.1", "user_agent": "curl", "metadata": {"reason": "wrong_password"},
            "created_at": 1000.0,
        }

    async def test_limit(self, storage):
        await storage.insert_audit_events([_audit_event(created_at=float(t)) for t in range(900, 910)])

        result = await storage.get_audit_events(window_seconds=200, limit=3, now=1000.0)

        assert [e["created_at"] for e in result["events"]] == [909.0, 908.0, 907.0]

    async def test_before_pages_to_older_events(self, storage):
        await storage.insert_audit_events([_audit_event(created_at=float(t)) for t in range(900, 910)])

        result = await storage.get_audit_events(window_seconds=200, limit=3, before=907.0, now=1000.0)

        assert [e["created_at"] for e in result["events"]] == [906.0, 905.0, 904.0]

    async def test_event_type_matches_the_type_and_the_types_under_it(self, storage):
        await storage.insert_audit_events([
            _audit_event("auth.login.success", created_at=901.0),
            _audit_event("auth.login.failure", created_at=902.0),
            _audit_event("auth.loginx", created_at=903.0),
            _audit_event("auth.api_key.created", created_at=904.0),
            _audit_event("auth.login", created_at=905.0),
        ])

        result = await storage.get_audit_events(window_seconds=200, limit=20, event_type="auth.login", now=1000.0)

        assert [e["event_type"] for e in result["events"]] == ["auth.login", "auth.login.failure", "auth.login.success"]

    async def test_event_type_underscore_is_not_a_wildcard(self, storage):
        await storage.insert_audit_events([
            _audit_event("auth.account_closed", created_at=901.0),
            _audit_event("auth.accountXclosed", created_at=902.0),
        ])

        result = await storage.get_audit_events(
            window_seconds=200, limit=20, event_type="auth.account_closed", now=1000.0,
        )

        assert [e["event_type"] for e in result["events"]] == ["auth.account_closed"]


class TestGetSummary:
    async def test_empty_window_returns_zeroed_dict(self, storage):
        summary = await storage.get_summary(window_seconds=60, now=1000.0)
        assert summary == {
            "window_seconds": 60,
            "request_count": 0,
            "rps": 0.0,
            "rps_change_pct": None,
            "error_rate": 0.0,
            "error_count": 0,
            "error_rate_change_pp": None,
            "p50_duration_ms": 0.0,
            "p95_duration_ms": 0.0,
            "p99_duration_ms": 0.0,
            "p95_change_pct": None,
        }

    async def test_computes_rps_error_rate_and_percentiles(self, storage):
        # 10 requests in the last 60s: 2 server errors, durations 1..10 ms.
        await storage.insert_requests([
            {
                "request_id": f"r{i}", "method": "GET", "route": "/x", "path": "/x",
                "status_code": 500 if i < 2 else 200, "duration_ms": float(i + 1),
                "req_bytes": None, "resp_bytes": None, "user_id": None,
                "created_at": 990.0 + i,
            }
            for i in range(10)
        ])

        summary = await storage.get_summary(window_seconds=60, now=1000.0)

        assert summary["request_count"] == 10
        assert summary["rps"] == 10 / 60
        assert summary["error_rate"] == 0.2
        assert summary["error_count"] == 2
        assert summary["p50_duration_ms"] == 5.0  # ceil(0.5*10)=5th -> index 4 -> value 5.0
        assert summary["p95_duration_ms"] == 10.0  # ceil(0.95*10)=10th -> index 9 -> value 10.0
        assert summary["p99_duration_ms"] == 10.0
        # No traffic in the prior [880, 940) window to compare against.
        assert summary["rps_change_pct"] is None
        assert summary["error_rate_change_pp"] is None
        assert summary["p95_change_pct"] is None

    async def test_requests_outside_window_are_excluded(self, storage):
        await storage.insert_requests([{
            "request_id": "old", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
            "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None,
            "user_id": None, "created_at": 0.0,
        }])

        summary = await storage.get_summary(window_seconds=60, now=1000.0)
        assert summary["request_count"] == 0

    async def test_trend_deltas_compare_against_prior_window(self, storage):
        # Prior window [880, 940): 4 requests, all durations 10ms, 0 errors.
        # Current window [940, 1000): 8 requests, all durations 20ms, 2 errors.
        await storage.insert_requests([
            {
                "request_id": f"prev{i}", "method": "GET", "route": "/x", "path": "/x",
                "status_code": 200, "duration_ms": 10.0, "req_bytes": None,
                "resp_bytes": None, "user_id": None, "created_at": 900.0 + i,
            }
            for i in range(4)
        ] + [
            {
                "request_id": f"cur{i}", "method": "GET", "route": "/x", "path": "/x",
                "status_code": 500 if i < 2 else 200, "duration_ms": 20.0, "req_bytes": None,
                "resp_bytes": None, "user_id": None, "created_at": 950.0 + i,
            }
            for i in range(8)
        ])

        summary = await storage.get_summary(window_seconds=60, now=1000.0)

        # rps doubled: prev 4/60, current 8/60 -> +100%
        assert summary["rps_change_pct"] == pytest.approx(100.0)
        # error rate: prev 0.0, current 0.25 -> +0.25pp
        assert summary["error_rate_change_pp"] == pytest.approx(0.25)
        # p95 duration: prev 10ms, current 20ms -> +100%
        assert summary["p95_change_pct"] == pytest.approx(100.0)

    async def test_request_created_exactly_at_now_is_counted(self, storage):
        # now_ts is sampled with time.time() right before this query, on a
        # clock whose resolution can be coarser than the gap between an
        # insert and the read -- a request logged an instant ago can end up
        # with created_at == now_ts exactly. The current window's upper
        # bound must be inclusive or this row silently drops out of its own
        # window (this reproduced as a real flake in test_router.py).
        await storage.insert_requests([{
            "request_id": "r1", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
            "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None,
            "user_id": None, "created_at": 1000.0,
        }])

        summary = await storage.get_summary(window_seconds=60, now=1000.0)
        assert summary["request_count"] == 1

    async def test_request_at_current_previous_boundary_counts_once(self, storage):
        # created_at == now - window_seconds sits exactly on the boundary
        # between the current window's inclusive lo and the prior window's
        # exclusive hi -- must land in current only, never both.
        await storage.insert_requests([{
            "request_id": "r1", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
            "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None,
            "user_id": None, "created_at": 940.0,
        }])

        summary = await storage.get_summary(window_seconds=60, now=1000.0)
        assert summary["request_count"] == 1
        assert summary["rps_change_pct"] is None  # prior window empty, not double-counted into it


class TestGetRouteBreakdown:
    async def test_empty_window_returns_no_routes(self, storage):
        breakdown = await storage.get_route_breakdown(window_seconds=60, now=1000.0)
        assert breakdown == {"window_seconds": 60, "routes": []}

    async def test_groups_by_route_and_method(self, storage):
        await storage.insert_requests([
            # 3x GET /users, one a 500, durations 1/2/3ms
            {"request_id": "r1", "method": "GET", "route": "/users", "path": "/users", "status_code": 200,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 990.0},
            {"request_id": "r2", "method": "GET", "route": "/users", "path": "/users", "status_code": 200,
             "duration_ms": 2.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 991.0},
            {"request_id": "r3", "method": "GET", "route": "/users", "path": "/users", "status_code": 500,
             "duration_ms": 3.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 992.0},
            # 1x POST /users -- same route, different method, must not merge with GET
            {"request_id": "r4", "method": "POST", "route": "/users", "path": "/users", "status_code": 201,
             "duration_ms": 5.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 993.0},
        ])

        breakdown = await storage.get_route_breakdown(window_seconds=60, now=1000.0)
        routes = {(r["route"], r["method"]): r for r in breakdown["routes"]}

        get_users = routes[("/users", "GET")]
        assert get_users["request_count"] == 3
        assert get_users["error_count"] == 1
        assert get_users["avg_duration_ms"] == 2.0
        assert get_users["p95_duration_ms"] == 3.0
        assert get_users["p99_duration_ms"] == 3.0

        post_users = routes[("/users", "POST")]
        assert post_users["request_count"] == 1
        assert post_users["error_count"] == 0

    async def test_resolves_model_name_placeholder_into_separate_rows(self, storage):
        # Both hit the same shared CRUD template ("/{model_name}/fetch") but
        # for different models -- must split into "/users/fetch" and
        # "/orders/fetch" instead of merging into one templated row.
        await storage.insert_requests([
            {"request_id": "u1", "method": "GET", "route": "/{model_name}/fetch", "path": "/users/fetch",
             "status_code": 200, "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None,
             "user_id": None, "created_at": 990.0},
            {"request_id": "o1", "method": "GET", "route": "/{model_name}/fetch", "path": "/orders/fetch",
             "status_code": 200, "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None,
             "user_id": None, "created_at": 991.0},
        ])

        breakdown = await storage.get_route_breakdown(window_seconds=60, now=1000.0)
        routes = {(r["route"], r["method"]): r for r in breakdown["routes"]}

        assert routes[("/users/fetch", "GET")]["request_count"] == 1
        assert routes[("/orders/fetch", "GET")]["request_count"] == 1

    async def test_sorted_by_last_seen_descending(self, storage):
        # /a has 3x the traffic of /b, but /b's most recent hit is later --
        # /b must still rank first, since sort key is recency, not volume.
        await storage.insert_requests([
            {"request_id": "a1", "method": "GET", "route": "/a", "path": "/a", "status_code": 200,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 990.0},
            {"request_id": "a2", "method": "GET", "route": "/a", "path": "/a", "status_code": 200,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 991.0},
            {"request_id": "a3", "method": "GET", "route": "/a", "path": "/a", "status_code": 200,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 992.0},
            {"request_id": "b1", "method": "GET", "route": "/b", "path": "/b", "status_code": 200,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 995.0},
        ])

        breakdown = await storage.get_route_breakdown(window_seconds=60, now=1000.0)
        assert [r["route"] for r in breakdown["routes"]] == ["/b", "/a"]

    async def test_last_seen_is_the_max_created_at_in_the_group(self, storage):
        await storage.insert_requests([
            {"request_id": "r1", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 990.0},
            {"request_id": "r2", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 997.0},
            {"request_id": "r3", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 993.0},
        ])

        breakdown = await storage.get_route_breakdown(window_seconds=60, now=1000.0)
        assert breakdown["routes"][0]["last_seen"] == 997.0

    async def test_requests_outside_window_are_excluded(self, storage):
        await storage.insert_requests([{
            "request_id": "old", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
            "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None,
            "user_id": None, "created_at": 0.0,
        }])

        breakdown = await storage.get_route_breakdown(window_seconds=60, now=1000.0)
        assert breakdown["routes"] == []


class TestGetTimeseries:
    async def test_empty_window_returns_zero_filled_buckets(self, storage):
        result = await storage.get_timeseries(window_seconds=60, bucket_seconds=10, now=1000.0)
        assert result["window_seconds"] == 60
        assert result["bucket_seconds"] == 10
        assert len(result["buckets"]) == 6
        assert all(
            b["request_count"] == 0 and b["avg_duration_ms"] == 0.0
            and b["error_count"] == 0 and b["error_rate"] == 0.0
            for b in result["buckets"]
        )

    async def test_default_bucket_seconds_is_window_over_30(self, storage):
        result = await storage.get_timeseries(window_seconds=300, now=1000.0)
        assert result["bucket_seconds"] == 10
        assert len(result["buckets"]) == 30

    async def test_groups_requests_into_correct_bucket(self, storage):
        await storage.insert_requests([
            # bucket 0 covers [940, 950)
            {"request_id": "a", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
             "duration_ms": 10.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 945.0},
            # bucket 5 (last) covers [990, 1000]
            {"request_id": "b", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
             "duration_ms": 2.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 995.0},
            {"request_id": "c", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
             "duration_ms": 4.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 999.0},
        ])

        result = await storage.get_timeseries(window_seconds=60, bucket_seconds=10, now=1000.0)
        buckets = result["buckets"]

        assert buckets[0]["request_count"] == 1
        assert buckets[0]["avg_duration_ms"] == 10.0
        assert buckets[5]["request_count"] == 2
        assert buckets[5]["avg_duration_ms"] == 3.0
        assert sum(b["request_count"] for b in buckets[1:5]) == 0

    async def test_error_count_and_rate_per_bucket(self, storage):
        await storage.insert_requests([
            # bucket 0: 2 requests, 1 error -> error_rate 0.5
            {"request_id": "a", "method": "GET", "route": "/x", "path": "/x", "status_code": 500,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 945.0},
            {"request_id": "b", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 946.0},
        ])

        result = await storage.get_timeseries(window_seconds=60, bucket_seconds=10, now=1000.0)
        bucket0 = result["buckets"][0]

        assert bucket0["error_count"] == 1
        assert bucket0["error_rate"] == 0.5

    async def test_request_exactly_at_now_lands_in_last_bucket(self, storage):
        await storage.insert_requests([{
            "request_id": "edge", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
            "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 1000.0,
        }])

        result = await storage.get_timeseries(window_seconds=60, bucket_seconds=10, now=1000.0)
        assert result["buckets"][-1]["request_count"] == 1

    async def test_request_exactly_at_cutoff_lands_in_first_bucket(self, storage):
        await storage.insert_requests([{
            "request_id": "edge", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
            "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 940.0,
        }])

        result = await storage.get_timeseries(window_seconds=60, bucket_seconds=10, now=1000.0)
        assert result["buckets"][0]["request_count"] == 1

    async def test_requests_outside_window_are_excluded(self, storage):
        await storage.insert_requests([{
            "request_id": "old", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
            "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 0.0,
        }])

        result = await storage.get_timeseries(window_seconds=60, bucket_seconds=10, now=1000.0)
        assert all(b["request_count"] == 0 for b in result["buckets"])


class TestGetLatencyHistogram:
    async def test_empty_window_returns_zero_counts(self, storage):
        result = await storage.get_latency_histogram(window_seconds=60, now=1000.0)
        assert result["window_seconds"] == 60
        assert result["total_count"] == 0
        assert len(result["buckets"]) == 11
        assert all(b["count"] == 0 for b in result["buckets"])
        assert result["buckets"][0] == {"min_ms": 0, "max_ms": 25, "count": 0}
        assert result["buckets"][-1] == {"min_ms": 10000, "max_ms": None, "count": 0}

    async def test_buckets_durations_by_fixed_edges(self, storage):
        await storage.insert_requests([
            {"request_id": "a", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
             "duration_ms": 10.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 990.0},
            {"request_id": "b", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
             "duration_ms": 30.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 991.0},
            {"request_id": "c", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
             "duration_ms": 15000.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 992.0},
        ])

        result = await storage.get_latency_histogram(window_seconds=60, now=1000.0)
        buckets = result["buckets"]

        assert result["total_count"] == 3
        assert buckets[0]["count"] == 1  # 10ms -> [0, 25)
        assert buckets[1]["count"] == 1  # 30ms -> [25, 50)
        assert buckets[-1]["count"] == 1  # 15000ms -> [10000, None)
        assert sum(b["count"] for b in buckets) == 3

    async def test_value_exactly_on_an_edge_falls_in_the_upper_bucket(self, storage):
        await storage.insert_requests([{
            "request_id": "edge", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
            "duration_ms": 25.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 990.0,
        }])

        result = await storage.get_latency_histogram(window_seconds=60, now=1000.0)
        buckets = result["buckets"]

        assert buckets[0]["count"] == 0  # [0, 25) excludes 25.0
        assert buckets[1]["count"] == 1  # [25, 50) includes 25.0

    async def test_requests_outside_window_are_excluded(self, storage):
        await storage.insert_requests([{
            "request_id": "old", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
            "duration_ms": 30.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 0.0,
        }])

        result = await storage.get_latency_histogram(window_seconds=60, now=1000.0)
        assert result["total_count"] == 0


class TestGetRecentRequests:
    async def test_empty_window_returns_no_requests(self, storage):
        result = await storage.get_recent_requests(window_seconds=60, now=1000.0)
        assert result == {"window_seconds": 60, "requests": []}

    async def test_no_status_class_returns_every_status(self, storage):
        await storage.insert_requests([
            {"request_id": "ok", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 990.0},
            {"request_id": "client_err", "method": "GET", "route": "/x", "path": "/x", "status_code": 404,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 991.0},
            {"request_id": "server_err", "method": "GET", "route": "/x", "path": "/x", "status_code": 500,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 992.0},
        ])

        result = await storage.get_recent_requests(window_seconds=60, now=1000.0)

        assert len(result["requests"]) == 3

    async def test_status_class_filters_to_that_family(self, storage):
        await storage.insert_requests([
            {"request_id": "ok", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 990.0},
            {"request_id": "client_err", "method": "GET", "route": "/x", "path": "/x", "status_code": 401,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 991.0},
            {"request_id": "server_err", "method": "GET", "route": "/x", "path": "/x", "status_code": 500,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 992.0},
        ])

        result = await storage.get_recent_requests(window_seconds=60, status_class="4xx", now=1000.0)

        assert len(result["requests"]) == 1
        assert result["requests"][0]["request_id"] == "client_err"

    async def test_newest_first(self, storage):
        await storage.insert_requests([
            {"request_id": "older", "method": "GET", "route": "/x", "path": "/x", "status_code": 500,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 990.0},
            {"request_id": "newer", "method": "GET", "route": "/x", "path": "/x", "status_code": 500,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 995.0},
        ])

        result = await storage.get_recent_requests(window_seconds=60, now=1000.0)

        assert [r["request_id"] for r in result["requests"]] == ["newer", "older"]

    async def test_limit_caps_result_count(self, storage):
        await storage.insert_requests([
            {"request_id": f"e{i}", "method": "GET", "route": "/x", "path": "/x", "status_code": 500,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 990.0 + i}
            for i in range(5)
        ])

        result = await storage.get_recent_requests(window_seconds=60, limit=2, now=1000.0)

        assert len(result["requests"]) == 2
        assert [r["request_id"] for r in result["requests"]] == ["e4", "e3"]

    async def test_requests_outside_window_are_excluded(self, storage):
        await storage.insert_requests([{
            "request_id": "old", "method": "GET", "route": "/x", "path": "/x", "status_code": 500,
            "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None,
            "user_id": None, "created_at": 0.0,
        }])

        result = await storage.get_recent_requests(window_seconds=60, now=1000.0)
        assert result["requests"] == []


class TestGetTrace:
    async def test_merges_all_four_tables_for_one_request(self, storage):
        await storage.insert_requests([{
            "request_id": "r1", "method": "POST", "route": "/users", "path": "/users",
            "status_code": 201, "duration_ms": 20.0, "req_bytes": 50,
            "resp_bytes": 120, "user_id": "u1", "created_at": 100.0,
        }])
        await storage.insert_steps([
            {"request_id": "r1", "module": "users", "step": "create",
             "duration_ms": 15.0, "status": "success", "cache_status": "hit",
             "db_duration_ms": 0.0, "provider_duration_ms": 0.0, "created_at": 101.0},
        ])
        await storage.insert_errors([
            {"request_id": "r1", "exception": "ValueError", "traceback": "trace",
             "created_at": 102.0},
        ])
        await storage.insert_logs([
            {"request_id": "r1", "logger": "users", "level": "INFO",
             "message": "created", "created_at": 100.5},
            {"request_id": "r1", "logger": "users", "level": "ERROR",
             "message": "rollback", "created_at": 103.0},
        ])

        # Unrelated request -- must not leak into r1's trace.
        await storage.insert_requests([{
            "request_id": "other", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
            "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None,
            "user_id": None, "created_at": 200.0,
        }])

        trace = await storage.get_trace("r1")

        assert trace["request"]["request_id"] == "r1"
        assert trace["request"]["status_code"] == 201
        assert len(trace["steps"]) == 1
        assert trace["steps"][0]["module"] == "users"
        assert trace["steps"][0]["cache_status"] == "hit"
        assert trace["steps"][0]["db_duration_ms"] == 0.0
        assert trace["steps"][0]["provider_duration_ms"] == 0.0
        assert len(trace["errors"]) == 1
        assert trace["errors"][0]["exception"] == "ValueError"
        assert [log["message"] for log in trace["logs"]] == ["created", "rollback"]

    async def test_unknown_request_id_returns_none_request_and_empty_lists(self, storage):
        trace = await storage.get_trace("does-not-exist")
        assert trace["request"] is None
        assert trace["steps"] == []
        assert trace["errors"] == []
        assert trace["logs"] == []


class TestEvaluateMetric:
    async def test_5xx_rate(self, storage):
        await storage.insert_requests([
            {"request_id": "r1", "method": "GET", "route": "/x", "path": "/x", "status_code": 500,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 995.0},
            {"request_id": "r2", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 996.0},
            {"request_id": "r3", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 997.0},
            {"request_id": "r4", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 998.0},
        ])
        result = await storage.evaluate_metric("5xx_rate", window_seconds=60, now=1000.0)
        assert result == {"value": 0.25, "sample_count": 4}

    async def test_5xx_rate_zero_traffic_is_zero_not_none(self, storage):
        result = await storage.evaluate_metric("5xx_rate", window_seconds=60, now=1000.0)
        assert result == {"value": 0.0, "sample_count": 0}

    async def test_4xx_rate(self, storage):
        await storage.insert_requests([
            {"request_id": "r1", "method": "GET", "route": "/x", "path": "/x", "status_code": 404,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 995.0},
            {"request_id": "r2", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 996.0},
        ])
        result = await storage.evaluate_metric("4xx_rate", window_seconds=60, now=1000.0)
        assert result == {"value": 0.5, "sample_count": 2}

    async def test_5xx_count(self, storage):
        await storage.insert_requests([
            {"request_id": "r1", "method": "GET", "route": "/x", "path": "/x", "status_code": 500,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 995.0},
            {"request_id": "r2", "method": "GET", "route": "/x", "path": "/x", "status_code": 503,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 996.0},
            {"request_id": "r3", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 997.0},
        ])
        result = await storage.evaluate_metric("5xx_count", window_seconds=60, now=1000.0)
        assert result == {"value": 2.0, "sample_count": 3}

    async def test_request_rate(self, storage):
        await storage.insert_requests([
            {"request_id": f"r{i}", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
             "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 990.0 + i}
            for i in range(6)
        ])
        result = await storage.evaluate_metric("request_rate", window_seconds=60, now=1000.0)
        assert result == {"value": 6 / 60, "sample_count": 6}

    async def test_request_rate_zero_traffic_is_a_real_zero(self, storage):
        # A "request_rate < threshold" traffic-drop rule needs true silence
        # to be a comparable 0.0, not None -- see storage.py's docstring.
        result = await storage.evaluate_metric("request_rate", window_seconds=60, now=1000.0)
        assert result == {"value": 0.0, "sample_count": 0}

    async def test_p95_latency(self, storage):
        await storage.insert_requests([
            {"request_id": f"r{i}", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
             "duration_ms": float(i + 1), "req_bytes": None, "resp_bytes": None,
             "user_id": None, "created_at": 970.0 + i}
            for i in range(20)
        ])
        result = await storage.evaluate_metric("p95_latency", window_seconds=60, now=1000.0)
        assert result == {"value": 19.0, "sample_count": 20}

    async def test_p95_latency_zero_traffic_is_none_not_zero(self, storage):
        result = await storage.evaluate_metric("p95_latency", window_seconds=60, now=1000.0)
        assert result == {"value": None, "sample_count": 0}

    async def test_p99_latency(self, storage):
        await storage.insert_requests([
            {"request_id": f"r{i}", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
             "duration_ms": float(i + 1), "req_bytes": None, "resp_bytes": None,
             "user_id": None, "created_at": 880.0 + i}
            for i in range(100)
        ])
        result = await storage.evaluate_metric("p99_latency", window_seconds=120, now=1000.0)
        assert result == {"value": 99.0, "sample_count": 100}

    async def test_requests_outside_window_are_excluded(self, storage):
        await storage.insert_requests([{
            "request_id": "old", "method": "GET", "route": "/x", "path": "/x", "status_code": 500,
            "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None,
            "user_id": None, "created_at": 0.0,
        }])
        result = await storage.evaluate_metric("5xx_rate", window_seconds=60, now=1000.0)
        assert result == {"value": 0.0, "sample_count": 0}

    async def test_unsupported_metric_raises(self, storage):
        with pytest.raises(ValueError, match="unsupported metric"):
            await storage.evaluate_metric("cpu_pct", window_seconds=60, now=1000.0)

    async def test_route_filter_by_model_name_matches_all_its_operations(self, storage):
        # CRUD routes share one templated "route" across every model --
        # only "path" distinguishes which model, same as get_route_breakdown.
        await storage.insert_requests([
            {"request_id": "p1", "method": "GET", "route": "/{model_name}/fetch", "path": "/posts/fetch",
             "status_code": 500, "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None,
             "user_id": None, "created_at": 995.0},
            {"request_id": "p2", "method": "POST", "route": "/{model_name}/create", "path": "/posts/create",
             "status_code": 200, "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None,
             "user_id": None, "created_at": 996.0},
            {"request_id": "o1", "method": "GET", "route": "/{model_name}/fetch", "path": "/orders/fetch",
             "status_code": 500, "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None,
             "user_id": None, "created_at": 997.0},
        ])
        result = await storage.evaluate_metric(
            "5xx_rate", window_seconds=60, routes=["posts"], now=1000.0
        )
        # Both /posts/* rows count (fetch + create), the /orders/* row is excluded.
        assert result == {"value": 0.5, "sample_count": 2}

    async def test_route_filter_by_literal_custom_path(self, storage):
        await storage.insert_requests([
            {"request_id": "w1", "method": "POST", "route": "/webhook/stripe", "path": "/webhook/stripe",
             "status_code": 500, "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None,
             "user_id": None, "created_at": 995.0},
            {"request_id": "w2", "method": "POST", "route": "/webhook/other", "path": "/webhook/other",
             "status_code": 500, "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None,
             "user_id": None, "created_at": 996.0},
        ])
        result = await storage.evaluate_metric(
            "5xx_rate", window_seconds=60, routes=["/webhook/stripe"], now=1000.0
        )
        assert result == {"value": 1.0, "sample_count": 1}

    async def test_route_filter_survives_a_kirak_prefix(self, storage):
        # A configured kirak_prefix lands ahead of the model segment in both
        # route and path -- matching by contiguous subsequence (not prefix)
        # means the filter still finds "posts" regardless of what precedes it.
        await storage.insert_requests([
            {"request_id": "p1", "method": "GET", "route": "/api/v1/{model_name}/fetch",
             "path": "/api/v1/posts/fetch", "status_code": 500, "duration_ms": 1.0,
             "req_bytes": None, "resp_bytes": None, "user_id": None, "created_at": 995.0},
        ])
        result = await storage.evaluate_metric(
            "5xx_rate", window_seconds=60, routes=["posts"], now=1000.0
        )
        assert result == {"value": 1.0, "sample_count": 1}

    async def test_no_route_filter_when_routes_is_none_or_empty(self, storage):
        await storage.insert_requests([
            {"request_id": "p1", "method": "GET", "route": "/{model_name}/fetch", "path": "/posts/fetch",
             "status_code": 500, "duration_ms": 1.0, "req_bytes": None, "resp_bytes": None,
             "user_id": None, "created_at": 995.0},
        ])
        assert (await storage.evaluate_metric("5xx_rate", window_seconds=60, routes=None, now=1000.0))["sample_count"] == 1
        assert (await storage.evaluate_metric("5xx_rate", window_seconds=60, routes=[], now=1000.0))["sample_count"] == 1


# ---------------------------------------------------------------------------
# AI usage
# ---------------------------------------------------------------------------

def _ai_run(**overrides):
    run = {
        "run_id": "run-1", "agent_name": "billing-agent", "model": "anthropic:claude-sonnet-5",
        "provider": "anthropic", "input_tokens": 100, "output_tokens": 50, "total_tokens": 150,
        "cost_usd": 0.01, "duration_ms": 500.0, "turns": 1, "tool_call_count": 0,
        "status": "completed", "error_code": None, "conversation_id": None, "user_id": "u1",
        "created_at": 1000.0, "cached_input_tokens": 0, "thinking_tokens": 0, "thinking_cost_usd": None,
    }
    run.update(overrides)
    return run


def _ai_tool_call(**overrides):
    call = {
        "run_id": "run-1", "tool_name": "Customer.list", "duration_ms": 20.0,
        "status": "completed", "created_at": 1000.0,
    }
    call.update(overrides)
    return call


class TestAISchema:
    async def test_ai_tables_created(self, storage):
        rows = await storage._fetch_all(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        )
        names = {row["name"] for row in rows}
        assert {"ai_runs", "ai_tool_calls"} <= names

    async def test_ai_indexes_created(self, storage):
        rows = await storage._fetch_all(
            "SELECT name FROM sqlite_master WHERE type = 'index' ORDER BY name"
        )
        names = {row["name"] for row in rows}
        assert "idx_ai_runs_created_at" in names
        assert "idx_ai_runs_agent_name" in names
        assert "idx_ai_runs_model" in names
        assert "idx_ai_tool_calls_run_id" in names
        assert "idx_ai_tool_calls_tool_name" in names


class TestAIBatchInsert:
    async def test_insert_ai_runs(self, storage):
        await storage.insert_ai_runs([_ai_run()])
        rows = await storage._fetch_all("SELECT * FROM ai_runs")
        assert len(rows) == 1
        assert rows[0]["agent_name"] == "billing-agent"
        assert rows[0]["cost_usd"] == 0.01

    async def test_insert_ai_tool_calls(self, storage):
        await storage.insert_ai_tool_calls([_ai_tool_call()])
        rows = await storage._fetch_all("SELECT * FROM ai_tool_calls")
        assert len(rows) == 1
        assert rows[0]["tool_name"] == "Customer.list"

    async def test_ai_tables_swept_by_retention(self, storage):
        await storage.insert_ai_runs([_ai_run(created_at=1.0), _ai_run(run_id="run-2", created_at=100.0)])
        await storage.insert_ai_tool_calls([_ai_tool_call(created_at=1.0), _ai_tool_call(run_id="run-2", created_at=100.0)])
        await storage.delete_older_than(50.0)
        assert len(await storage._fetch_all("SELECT * FROM ai_runs")) == 1
        assert len(await storage._fetch_all("SELECT * FROM ai_tool_calls")) == 1


class TestGetAISummary:
    async def test_empty_window_returns_zeros_and_nones(self, storage):
        result = await storage.get_ai_summary(window_seconds=60, now=1000.0)
        assert result == {
            "window_seconds": 60, "run_count": 0, "completed_count": 0, "failed_count": 0,
            "error_rate": 0.0, "total_cost_usd": 0.0, "total_input_tokens": 0,
            "total_output_tokens": 0, "total_tokens": 0, "total_thinking_tokens": 0,
            "total_cached_input_tokens": 0, "total_thinking_cost_usd": 0.0, "avg_cost_usd": None,
            "avg_duration_ms": None, "p95_duration_ms": None,
        }

    async def test_thinking_and_cached_input_totals(self, storage):
        await storage.insert_ai_runs([
            _ai_run(run_id="r1", thinking_tokens=30, cached_input_tokens=60, created_at=990.0),
            _ai_run(run_id="r2", thinking_tokens=10, cached_input_tokens=0, created_at=991.0),
            _ai_run(run_id="r3", created_at=992.0),  # recorded by an older Kirak: both empty
        ])
        result = await storage.get_ai_summary(window_seconds=60, now=1000.0)
        assert (result["total_thinking_tokens"], result["total_cached_input_tokens"]) == (40, 60)

    async def test_thinking_cost_total(self, storage):
        await storage.insert_ai_runs([
            _ai_run(run_id="r1", thinking_tokens=300, thinking_cost_usd=0.006, created_at=990.0),
            _ai_run(run_id="r2", thinking_tokens=100, thinking_cost_usd=None, created_at=991.0),
        ])
        result = await storage.get_ai_summary(window_seconds=60, now=1000.0)
        assert result["total_thinking_tokens"] == 400
        assert result["total_thinking_cost_usd"] == pytest.approx(0.006)

    async def test_usage_details_are_returned_with_the_run(self, storage):
        await storage.insert_ai_runs([_ai_run(cached_input_tokens=80, thinking_tokens=30,
                                              thinking_cost_usd=0.0007)])
        detail = await storage.get_ai_run_detail("run-1")
        run = detail["run"]
        assert (run["cached_input_tokens"], run["thinking_tokens"], run["thinking_cost_usd"]) == (80, 30, 0.0007)

    async def test_mixed_statuses(self, storage):
        await storage.insert_ai_runs([
            _ai_run(run_id="r1", status="completed", cost_usd=0.01, duration_ms=100.0, created_at=990.0),
            _ai_run(run_id="r2", status="completed", cost_usd=0.02, duration_ms=200.0, created_at=991.0),
            _ai_run(run_id="r3", status="failed", cost_usd=0.0, duration_ms=50.0, created_at=992.0),
        ])
        result = await storage.get_ai_summary(window_seconds=60, now=1000.0)
        assert result["run_count"] == 3
        assert result["completed_count"] == 2
        assert result["failed_count"] == 1
        assert result["error_rate"] == pytest.approx(1 / 3)
        assert result["total_cost_usd"] == pytest.approx(0.03)
        assert result["avg_cost_usd"] == pytest.approx(0.01)
        assert result["avg_duration_ms"] == pytest.approx((100.0 + 200.0 + 50.0) / 3)

    async def test_window_excludes_runs_outside_it(self, storage):
        await storage.insert_ai_runs([_ai_run(created_at=100.0)])  # well outside a 60s window ending at 1000
        result = await storage.get_ai_summary(window_seconds=60, now=1000.0)
        assert result["run_count"] == 0


class TestGetAICostTimeseries:
    async def test_buckets_are_zero_filled_and_totals_correct(self, storage):
        await storage.insert_ai_runs([
            _ai_run(run_id="r1", cost_usd=0.01, input_tokens=10, output_tokens=5, status="completed", created_at=940.0),
            _ai_run(run_id="r2", cost_usd=0.02, input_tokens=20, output_tokens=10, status="failed", created_at=995.0),
        ])
        result = await storage.get_ai_cost_timeseries(window_seconds=60, bucket_seconds=30, now=1000.0)
        assert result["bucket_seconds"] == 30
        assert len(result["buckets"]) == 2
        assert result["buckets"][0]["run_count"] == 1
        assert result["buckets"][0]["cost_usd"] == pytest.approx(0.01)
        assert result["buckets"][1]["run_count"] == 1
        assert result["buckets"][1]["cost_usd"] == pytest.approx(0.02)
        assert result["buckets"][1]["error_count"] == 1

    async def test_default_bucket_seconds_is_window_over_30(self, storage):
        result = await storage.get_ai_cost_timeseries(window_seconds=300, now=1000.0)
        assert result["bucket_seconds"] == 10


class TestGetAIAgentBreakdown:
    async def test_grouped_and_sorted_by_cost_descending(self, storage):
        await storage.insert_ai_runs([
            _ai_run(run_id="r1", agent_name="cheap-agent", cost_usd=0.01, status="completed", created_at=990.0),
            _ai_run(run_id="r2", agent_name="expensive-agent", cost_usd=1.0, status="completed", created_at=991.0),
            _ai_run(run_id="r3", agent_name="expensive-agent", cost_usd=1.0, status="failed", created_at=992.0),
        ])
        result = await storage.get_ai_agent_breakdown(window_seconds=60, now=1000.0)
        agents = result["agents"]
        assert [a["agent_name"] for a in agents] == ["expensive-agent", "cheap-agent"]
        expensive = agents[0]
        assert expensive["run_count"] == 2
        assert expensive["total_cost_usd"] == pytest.approx(2.0)
        assert expensive["error_rate"] == pytest.approx(0.5)

    async def test_null_agent_name_is_its_own_group(self, storage):
        await storage.insert_ai_runs([_ai_run(agent_name=None)])
        result = await storage.get_ai_agent_breakdown(window_seconds=60, now=1000.0)
        assert result["agents"][0]["agent_name"] is None


class TestGetAIModelBreakdown:
    async def test_grouped_by_model_and_provider(self, storage):
        await storage.insert_ai_runs([
            _ai_run(run_id="r1", model="anthropic:claude-sonnet-5", provider="anthropic", cost_usd=0.01, created_at=990.0),
            _ai_run(run_id="r2", model="openai:gpt-5", provider="openai", cost_usd=0.5, created_at=991.0),
        ])
        result = await storage.get_ai_model_breakdown(window_seconds=60, now=1000.0)
        assert result["models"][0]["model"] == "openai:gpt-5"
        assert result["models"][0]["provider"] == "openai"


class TestGetAIToolBreakdown:
    async def test_grouped_and_sorted_by_call_count(self, storage):
        await storage.insert_ai_tool_calls([
            _ai_tool_call(tool_name="Customer.list", status="completed", duration_ms=10.0, created_at=990.0),
            _ai_tool_call(tool_name="Customer.list", status="failed", duration_ms=20.0, created_at=991.0),
            _ai_tool_call(tool_name="Customer.list", status="blocked", duration_ms=0.0, created_at=992.0),
            _ai_tool_call(tool_name="Order.create", status="completed", duration_ms=15.0, created_at=993.0),
        ])
        result = await storage.get_ai_tool_breakdown(window_seconds=60, now=1000.0)
        tools = result["tools"]
        assert tools[0]["tool_name"] == "Customer.list"
        assert tools[0]["call_count"] == 3
        assert tools[0]["failed_count"] == 1
        assert tools[0]["blocked_count"] == 1
        assert tools[0]["success_rate"] == pytest.approx(1 / 3)
        assert tools[1]["tool_name"] == "Order.create"
        assert tools[1]["success_rate"] == 1.0


class TestGetAIRecentRuns:
    async def test_newest_first_and_status_filter(self, storage):
        await storage.insert_ai_runs([
            _ai_run(run_id="r1", status="completed", created_at=990.0),
            _ai_run(run_id="r2", status="failed", created_at=991.0),
        ])
        all_runs = await storage.get_ai_recent_runs(window_seconds=60, now=1000.0)
        assert [r["run_id"] for r in all_runs["runs"]] == ["r2", "r1"]

        failed_only = await storage.get_ai_recent_runs(window_seconds=60, status="failed", now=1000.0)
        assert [r["run_id"] for r in failed_only["runs"]] == ["r2"]

    async def test_limit_is_respected(self, storage):
        await storage.insert_ai_runs([_ai_run(run_id=f"r{i}", created_at=900.0 + i) for i in range(5)])
        result = await storage.get_ai_recent_runs(window_seconds=200, limit=2, now=1000.0)
        assert len(result["runs"]) == 2


class TestGetAIRunDetail:
    async def test_run_plus_its_tool_calls(self, storage):
        await storage.insert_ai_runs([_ai_run(run_id="run-x")])
        await storage.insert_ai_tool_calls([
            _ai_tool_call(run_id="run-x", tool_name="A", created_at=1.0),
            _ai_tool_call(run_id="run-x", tool_name="B", created_at=2.0),
            _ai_tool_call(run_id="other-run", tool_name="C", created_at=3.0),
        ])
        detail = await storage.get_ai_run_detail("run-x")
        assert detail["run"]["run_id"] == "run-x"
        assert [c["tool_name"] for c in detail["tool_calls"]] == ["A", "B"]

    async def test_tool_call_error_message_is_returned(self, storage):
        await storage.insert_ai_runs([_ai_run(run_id="run-x")])
        await storage.insert_ai_tool_calls([
            _ai_tool_call(run_id="run-x", status="failed", error_message="ValueError: no customer 42"),
        ])
        detail = await storage.get_ai_run_detail("run-x")
        assert detail["tool_calls"][0]["error_message"] == "ValueError: no customer 42"

    async def test_existing_db_gets_error_message_column(self, tmp_path):
        import aiosqlite
        from kirak.monitoring.storage import MonitoringStorage

        path = str(tmp_path / "old.db")
        async with aiosqlite.connect(path) as conn:
            await conn.execute(
                "CREATE TABLE ai_tool_calls (id INTEGER PRIMARY KEY, run_id TEXT, tool_name TEXT, "
                "duration_ms REAL, status TEXT, created_at REAL)"
            )
            await conn.commit()

        s = MonitoringStorage(path)
        await s.connect()
        try:
            await s.insert_ai_tool_calls([_ai_tool_call(error_message="E: x")])
            rows = await s._fetch_all("SELECT error_message FROM ai_tool_calls")
        finally:
            await s.close()
        assert rows[0]["error_message"] == "E: x"

    async def test_thinking_and_cached_tokens_are_returned(self, storage):
        await storage.insert_ai_runs([_ai_run(run_id="run-x", thinking_tokens=30, cached_input_tokens=60)])
        detail = await storage.get_ai_run_detail("run-x")
        assert (detail["run"]["thinking_tokens"], detail["run"]["cached_input_tokens"]) == (30, 60)
        recent = await storage.get_ai_recent_runs(window_seconds=60, now=1000.0)
        assert (recent["runs"][0]["thinking_tokens"], recent["runs"][0]["cached_input_tokens"]) == (30, 60)

    async def test_a_run_from_an_older_producer_has_no_token_details(self, storage):
        details = ("thinking_tokens", "cached_input_tokens", "thinking_cost_usd")
        older = {k: v for k, v in _ai_run(run_id="run-x").items() if k not in details}
        await storage.insert_ai_runs([older])
        detail = await storage.get_ai_run_detail("run-x")
        assert all(detail["run"][k] is None for k in details)

    async def test_existing_db_gets_token_detail_columns(self, tmp_path):
        import aiosqlite
        from kirak.monitoring.storage import MonitoringStorage

        path = str(tmp_path / "old.db")
        async with aiosqlite.connect(path) as conn:
            await conn.execute(
                "CREATE TABLE ai_runs (id INTEGER PRIMARY KEY, run_id TEXT, agent_name TEXT, model TEXT, "
                "provider TEXT, input_tokens INTEGER, output_tokens INTEGER, total_tokens INTEGER, cost_usd REAL, "
                "duration_ms REAL, turns INTEGER, tool_call_count INTEGER, status TEXT, error_code TEXT, "
                "conversation_id TEXT, user_id TEXT, created_at REAL)"
            )
            await conn.commit()

        s = MonitoringStorage(path)
        await s.connect()
        try:
            await s.insert_ai_runs([_ai_run(thinking_tokens=30, cached_input_tokens=60)])
            rows = await s._fetch_all("SELECT thinking_tokens, cached_input_tokens FROM ai_runs")
        finally:
            await s.close()
        assert (rows[0]["thinking_tokens"], rows[0]["cached_input_tokens"]) == (30, 60)

    async def test_unknown_run_id_returns_none_row(self, storage):
        detail = await storage.get_ai_run_detail("does-not-exist")
        assert detail["run"] is None
        assert detail["tool_calls"] == []


class TestEvaluateAIMetric:
    async def test_ai_cost_rate(self, storage):
        await storage.insert_ai_runs([
            _ai_run(run_id="r1", cost_usd=0.6, created_at=995.0),
            _ai_run(run_id="r2", cost_usd=0.6, created_at=996.0),
        ])
        result = await storage.evaluate_ai_metric("ai_cost_rate", window_seconds=60, now=1000.0)
        assert result["value"] == pytest.approx(1.2 / 60)
        assert result["sample_count"] == 2

    async def test_ai_error_rate_zero_traffic_is_zero_not_none(self, storage):
        result = await storage.evaluate_ai_metric("ai_error_rate", window_seconds=60, now=1000.0)
        assert result == {"value": 0.0, "sample_count": 0}

    async def test_ai_error_rate(self, storage):
        await storage.insert_ai_runs([
            _ai_run(run_id="r1", status="failed", created_at=995.0),
            _ai_run(run_id="r2", status="completed", created_at=996.0),
        ])
        result = await storage.evaluate_ai_metric("ai_error_rate", window_seconds=60, now=1000.0)
        assert result == {"value": 0.5, "sample_count": 2}

    async def test_ai_token_rate(self, storage):
        await storage.insert_ai_runs([_ai_run(total_tokens=600, created_at=995.0)])
        result = await storage.evaluate_ai_metric("ai_token_rate", window_seconds=60, now=1000.0)
        assert result["value"] == pytest.approx(10.0)

    async def test_unsupported_metric_raises(self, storage):
        with pytest.raises(ValueError):
            await storage.evaluate_ai_metric("not_a_real_metric", window_seconds=60, now=1000.0)

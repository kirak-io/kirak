# SPDX-License-Identifier: Apache-2.0
"""Tests for kirak/monitoring/monitoring.py -- queue, flush loop, lifecycle."""

import asyncio
import time

from kirak.core.manifest import KirakManifest, MonitoringManifest
from kirak.monitoring.monitoring import MonitoringModule


class FakeScheduler:
    def __init__(self):
        self.registered_crons = []

    def cron(self, expression):
        def decorator(func):
            self.registered_crons.append((expression, func))
            return func
        return decorator


class _FakeHookBuilder:
    def __init__(self, kirak, model_name):
        self._kirak = kirak
        self._model_name = model_name

    def hook(self, hook_type):
        def decorator(func):
            self._kirak.registered_hooks.append((self._model_name, hook_type))
            return func
        return decorator


class FakeKirak:
    def __init__(self, manifest, models=None, scheduler=None, enabled_modules=None):
        self.manifest = manifest
        self.db = None
        self.auth = None
        self.models = models or {}
        self.registered_hooks = []
        if scheduler is not None:
            self.scheduler = scheduler
        if enabled_modules is not None:
            self.enabled_modules = enabled_modules

    def on(self, model_name):
        return _FakeHookBuilder(self, model_name)


def _make_module(tmp_path, models=None, scheduler=None, enabled_modules=None, **manifest_overrides):
    manifest_overrides.setdefault("db_path", str(tmp_path / "metrics.db"))
    manifest_overrides.setdefault("batch_interval_seconds", 3600)  # no auto-flush mid-test
    manifest = KirakManifest(monitoring=MonitoringManifest(**manifest_overrides))
    kirak = FakeKirak(manifest, models=models, scheduler=scheduler, enabled_modules=enabled_modules)
    return MonitoringModule(kirak_instance=kirak)


class TestLifecycle:
    async def test_start_creates_storage_and_queue(self, tmp_path):
        module = _make_module(tmp_path)
        await module.start()
        try:
            assert module._storage is not None
            assert module._request_queue is not None
            assert module.request_dropped_count == 0
        finally:
            await module.stop()

    async def test_start_survives_a_corrupt_store(self, tmp_path):
        (tmp_path / "metrics.db").write_bytes(b"\x00garbage" * 1000)
        module = _make_module(tmp_path)
        await module.start()
        try:
            assert await module._storage.ping()
            assert module._flush_task is not None and not module._flush_task.done()
        finally:
            await module.stop()

    async def test_stop_before_start_does_not_raise(self, tmp_path):
        module = _make_module(tmp_path)
        await module.stop()  # never started -- must be a safe no-op

    async def test_start_registers_step_hooks_for_every_model(self, tmp_path):
        from kirak.monitoring.hooks import _CRUD_OPERATIONS

        module = _make_module(tmp_path, models={"users": {}, "posts": {}})
        await module.start()
        try:
            registered = module._kirak_instance.registered_hooks
            models_count = len(module._kirak_instance.models)
            assert len(registered) == models_count * len(_CRUD_OPERATIONS) * 2  # before + after
            assert ("users", "before_create") in registered
            assert ("posts", "after_fetch") in registered
        finally:
            await module.stop()

    async def test_stop_flushes_queued_records_and_closes_storage(self, tmp_path):
        module = _make_module(tmp_path)
        await module.start()

        module.enqueue({
            "request_id": "r1", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
            "duration_ms": 1.0, "user_id": None, "req_bytes": None, "resp_bytes": None,
        })

        await module.stop()

        # Storage closed by stop() -- reopen independently to verify the row landed.
        from kirak.monitoring.storage import MonitoringStorage
        verify_storage = MonitoringStorage(str(tmp_path / "metrics.db"))
        await verify_storage.connect()
        try:
            rows = await verify_storage._fetch_all("SELECT * FROM http_requests")
            assert len(rows) == 1
            assert rows[0]["request_id"] == "r1"
        finally:
            await verify_storage.close()


class TestEnqueue:
    async def test_enqueue_before_start_is_dropped_silently(self, tmp_path):
        module = _make_module(tmp_path)
        module.enqueue({"request_id": "r1", "method": "GET", "route": "/x", "path": "/x",
                         "status_code": 200, "duration_ms": 1.0, "user_id": None,
                         "req_bytes": None, "resp_bytes": None})
        # No queue exists yet -- must not raise, and dropped_count is unaffected
        # (there's nothing to count against; the queue itself never existed).
        assert module.request_dropped_count == 0

    async def test_enqueue_stamps_created_at(self, tmp_path):
        module = _make_module(tmp_path)
        await module.start()
        try:
            before = asyncio.get_event_loop().time()
            module.enqueue({"request_id": "r1", "method": "GET", "route": "/x", "path": "/x",
                             "status_code": 200, "duration_ms": 1.0, "user_id": None,
                             "req_bytes": None, "resp_bytes": None})
            table, record = module._request_queue.get_nowait()
            assert table == "http_requests"
            assert isinstance(record["created_at"], float)
            assert record["created_at"] > 0
        finally:
            await module.stop()

    async def test_enqueue_error_routes_to_request_errors_bucket(self, tmp_path):
        module = _make_module(tmp_path)
        await module.start()
        try:
            module.enqueue_error({"request_id": "r1", "exception": "ValueError", "traceback": "tb"})
            table, record = module._request_queue.get_nowait()
            assert table == "request_errors"
            assert record["exception"] == "ValueError"
        finally:
            await module.stop()

    async def test_drop_oldest_on_queue_full(self, tmp_path):
        module = _make_module(tmp_path, queue_max_size=2)
        await module.start()
        try:
            module.enqueue({"request_id": "r1", "method": "GET", "route": "/x", "path": "/x",
                             "status_code": 200, "duration_ms": 1.0, "user_id": None,
                             "req_bytes": None, "resp_bytes": None})
            module.enqueue({"request_id": "r2", "method": "GET", "route": "/x", "path": "/x",
                             "status_code": 200, "duration_ms": 1.0, "user_id": None,
                             "req_bytes": None, "resp_bytes": None})
            assert module.request_dropped_count == 0

            # Queue is full (maxsize=2) -- this third item must evict r1, not be dropped itself.
            module.enqueue({"request_id": "r3", "method": "GET", "route": "/x", "path": "/x",
                             "status_code": 200, "duration_ms": 1.0, "user_id": None,
                             "req_bytes": None, "resp_bytes": None})
            assert module.request_dropped_count == 1

            remaining_ids = []
            while not module._request_queue.empty():
                _, record = module._request_queue.get_nowait()
                remaining_ids.append(record["request_id"])
            assert remaining_ids == ["r2", "r3"]
        finally:
            await module.stop()


class TestLogQueue:
    async def test_enqueue_log_before_start_is_dropped_silently(self, tmp_path):
        module = _make_module(tmp_path)
        module.enqueue_log({"request_id": "r1", "logger": "x", "level": "ERROR", "message": "m"})
        assert module.log_dropped_count == 0

    async def test_enqueue_log_stamps_created_at(self, tmp_path):
        module = _make_module(tmp_path)
        await module.start()
        try:
            module.enqueue_log({"request_id": "r1", "logger": "x", "level": "ERROR", "message": "m"})
            record = module._log_queue.get_nowait()
            assert isinstance(record["created_at"], float)
            assert record["created_at"] > 0
        finally:
            await module.stop()

    async def test_drop_oldest_on_log_queue_full(self, tmp_path):
        module = _make_module(tmp_path, log_queue_max_size=2)
        await module.start()
        try:
            module.enqueue_log({"request_id": "r1", "logger": "x", "level": "ERROR", "message": "m1"})
            module.enqueue_log({"request_id": "r2", "logger": "x", "level": "ERROR", "message": "m2"})
            assert module.log_dropped_count == 0

            module.enqueue_log({"request_id": "r3", "logger": "x", "level": "ERROR", "message": "m3"})
            assert module.log_dropped_count == 1
            # request_dropped_count is a separate counter -- must be unaffected.
            assert module.request_dropped_count == 0

            remaining = []
            while not module._log_queue.empty():
                remaining.append(module._log_queue.get_nowait()["request_id"])
            assert remaining == ["r2", "r3"]
        finally:
            await module.stop()

    async def test_start_registers_sink_and_stop_unregisters(self, tmp_path):
        import kirak.core.base_module as base_module_mod

        module = _make_module(tmp_path)
        assert base_module_mod._log_sink is None
        await module.start()
        try:
            assert base_module_mod._log_sink is not None
        finally:
            await module.stop()
        assert base_module_mod._log_sink is None


class TestFlushLoop:
    async def test_flush_once_writes_all_bucket_types_to_storage(self, tmp_path):
        module = _make_module(tmp_path)
        await module.start()
        try:
            module.enqueue({"request_id": "r1", "method": "GET", "route": "/x", "path": "/x",
                             "status_code": 200, "duration_ms": 1.0, "user_id": None,
                             "req_bytes": None, "resp_bytes": None})
            module.enqueue_error({"request_id": "r1", "exception": "ValueError", "traceback": "tb"})
            module.enqueue_log({"request_id": "r1", "logger": "x", "level": "ERROR", "message": "m"})

            await module._flush_once()

            requests_rows = await module._storage._fetch_all("SELECT * FROM http_requests")
            error_rows = await module._storage._fetch_all("SELECT * FROM request_errors")
            log_rows = await module._storage._fetch_all("SELECT * FROM logs")
            assert len(requests_rows) == 1
            assert len(error_rows) == 1
            assert len(log_rows) == 1
            # Queues drained -- a second flush with nothing new inserts nothing further.
            await module._flush_once()
            assert len(await module._storage._fetch_all("SELECT * FROM http_requests")) == 1
            assert len(await module._storage._fetch_all("SELECT * FROM logs")) == 1
        finally:
            await module.stop()

    async def test_flush_once_writes_audit_events(self, tmp_path):
        from kirak.monitoring.audit import emit_audit_event

        module = _make_module(tmp_path)
        await module.start()
        try:
            emit_audit_event("auth.login.failure", actor_email="a@example.com", metadata={"reason": "x"})
            module.enqueue({"request_id": "r1", "method": "POST", "route": "/auth/login",
                             "path": "/auth/login", "status_code": 401, "duration_ms": 1.0,
                             "user_id": None, "req_bytes": None, "resp_bytes": None})

            await module._flush_once()

            audit_rows = await module._storage._fetch_all("SELECT * FROM audit_events")
            assert len(audit_rows) == 1
            assert audit_rows[0]["event_type"] == "auth.login.failure"
            assert len(await module._storage._fetch_all("SELECT * FROM http_requests")) == 1
        finally:
            await module.stop()

    async def test_flush_checks_the_store_was_not_replaced(self, tmp_path):
        module = _make_module(tmp_path)
        await module.start()
        try:
            module._storage._identity = (-1, -1)  # as if metrics.db had been deleted / swapped
            module.enqueue({"request_id": "r1", "method": "GET", "route": "/x", "path": "/x",
                             "status_code": 200, "duration_ms": 1.0, "user_id": None,
                             "req_bytes": None, "resp_bytes": None})
            await module._flush_once()
            assert module._storage._identity != (-1, -1)
            assert len(await module._storage._fetch_all("SELECT * FROM http_requests")) == 1
        finally:
            await module.stop()

    async def test_flush_loop_survives_a_failing_flush(self, tmp_path):
        module = _make_module(tmp_path, batch_interval_seconds=1)
        module.config.batch_interval_seconds = 0.05
        await module.start()
        real_insert = module._storage.insert_requests
        calls = {"n": 0}

        async def insert_failing_once(records):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("disk full")
            await real_insert(records)

        module._storage.insert_requests = insert_failing_once
        record = {"method": "GET", "route": "/x", "path": "/x", "status_code": 200,
                  "duration_ms": 1.0, "user_id": None, "req_bytes": None, "resp_bytes": None}
        try:
            module.enqueue({"request_id": "r1", **record})
            await asyncio.sleep(0.2)
            module.enqueue({"request_id": "r2", **record})
            await asyncio.sleep(0.2)

            assert not module._flush_task.done()
            rows = await module._storage._fetch_all("SELECT request_id FROM http_requests")
            assert [row["request_id"] for row in rows] == ["r2"]
        finally:
            await module.stop()

    async def test_background_flush_loop_runs_on_interval(self, tmp_path):
        module = _make_module(tmp_path, batch_interval_seconds=1)
        # Override with a tiny real sleep interval for this one test.
        module.config.batch_interval_seconds = 0.05
        await module.start()
        try:
            module.enqueue({"request_id": "r1", "method": "GET", "route": "/x", "path": "/x",
                             "status_code": 200, "duration_ms": 1.0, "user_id": None,
                             "req_bytes": None, "resp_bytes": None})
            await asyncio.sleep(0.2)
            rows = await module._storage._fetch_all("SELECT * FROM http_requests")
            assert len(rows) == 1
        finally:
            await module.stop()


class TestRetention:
    async def test_scheduler_enabled_registers_cron_not_fallback_task(self, tmp_path):
        scheduler = FakeScheduler()
        module = _make_module(tmp_path, scheduler=scheduler, enabled_modules=["scheduler", "monitoring"])
        await module.start()
        try:
            assert len(scheduler.registered_crons) == 1
            expression, _func = scheduler.registered_crons[0]
            assert expression == "0 3 * * *"
            assert module._retention_task is None  # cron path -- no asyncio fallback task
        finally:
            await module.stop()

    async def test_scheduler_disabled_falls_back_to_asyncio_loop(self, tmp_path):
        module = _make_module(tmp_path, enabled_modules=["monitoring"])  # no scheduler
        await module.start()
        try:
            assert module._retention_task is not None
            assert not module._retention_task.done()
        finally:
            await module.stop()
        assert module._retention_task is None  # stop() cancels and clears it

    async def test_fallback_loop_runs_retention_at_startup(self, tmp_path):
        """The fallback loop slept 24 h before its first run, so a process restarted more
        often than daily never pruned."""
        from kirak.monitoring.storage import MonitoringStorage

        seed = MonitoringStorage(str(tmp_path / "metrics.db"))
        await seed.connect()
        await seed.insert_requests([{
            "request_id": "old", "method": "GET", "route": "/x", "path": "/x",
            "status_code": 200, "duration_ms": 1.0, "req_bytes": None,
            "resp_bytes": None, "user_id": None, "created_at": 0.0,
        }])
        await seed.close()

        module = _make_module(tmp_path, enabled_modules=["monitoring"])
        await module.start()
        try:
            await asyncio.sleep(0.2)
            assert await module._storage._fetch_all("SELECT * FROM http_requests") == []
        finally:
            await module.stop()

    async def test_fallback_loop_survives_a_failed_run(self, tmp_path, monkeypatch):
        from kirak.monitoring import retention

        calls = {"n": 0}

        async def failing_once(monitoring):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("disk full")

        monkeypatch.setattr(retention, "run_retention", failing_once)
        monkeypatch.setattr(retention, "_RETENTION_INTERVAL_SECONDS", 0.05)
        module = _make_module(tmp_path, enabled_modules=["monitoring"])
        await module.start()
        try:
            await asyncio.sleep(0.3)
            assert calls["n"] >= 2
            assert not module._retention_task.done()
        finally:
            await module.stop()

    async def test_falls_back_to_manifest_modules_when_enabled_modules_unset(self, tmp_path):
        scheduler = FakeScheduler()
        # enabled_modules deliberately omitted -- register_retention must fall
        # back to kirak.manifest.modules, which defaults to [] here, so this
        # should take the asyncio-fallback branch, not the cron branch.
        module = _make_module(tmp_path, scheduler=scheduler)
        await module.start()
        try:
            assert scheduler.registered_crons == []
            assert module._retention_task is not None
        finally:
            await module.stop()

    async def test_cron_job_invokes_run_retention(self, tmp_path):
        scheduler = FakeScheduler()
        module = _make_module(tmp_path, scheduler=scheduler, enabled_modules=["scheduler", "monitoring"])
        await module.start()
        try:
            module.enqueue({"request_id": "old", "method": "GET", "route": "/x", "path": "/x",
                             "status_code": 200, "duration_ms": 1.0, "user_id": None,
                             "req_bytes": None, "resp_bytes": None})
            await module._flush_once()
            # Backdate the row so retention_days=7 (default) definitely sweeps it.
            await module._storage._conn.execute(
                "UPDATE http_requests SET created_at = 0 WHERE request_id = 'old'"
            )
            await module._storage._conn.commit()

            _expression, cron_func = scheduler.registered_crons[0]
            await cron_func({})

            rows = await module._storage._fetch_all("SELECT * FROM http_requests")
            assert rows == []
        finally:
            await module.stop()


class TestAIQueue:
    async def test_enqueue_ai_run_before_start_is_dropped_silently(self, tmp_path):
        module = _make_module(tmp_path)
        module.enqueue_ai_run({"run_id": "r1"})
        assert module.ai_dropped_count == 0

    async def test_enqueue_ai_run_stamps_created_at(self, tmp_path):
        module = _make_module(tmp_path)
        await module.start()
        try:
            module.enqueue_ai_run({"run_id": "r1"})
            table, record = module._ai_queue.get_nowait()
            assert table == "ai_runs"
            assert isinstance(record["created_at"], float)
            assert record["created_at"] > 0
        finally:
            await module.stop()

    async def test_enqueue_ai_tool_call_routes_to_ai_tool_calls_bucket(self, tmp_path):
        module = _make_module(tmp_path)
        await module.start()
        try:
            module.enqueue_ai_tool_call({"run_id": "r1", "tool_name": "Customer.list"})
            table, record = module._ai_queue.get_nowait()
            assert table == "ai_tool_calls"
            assert record["tool_name"] == "Customer.list"
        finally:
            await module.stop()

    async def test_drop_oldest_on_ai_queue_full(self, tmp_path):
        module = _make_module(tmp_path, queue_max_size=2)
        await module.start()
        try:
            module.enqueue_ai_run({"run_id": "r1"})
            module.enqueue_ai_run({"run_id": "r2"})
            assert module.ai_dropped_count == 0

            module.enqueue_ai_run({"run_id": "r3"})
            assert module.ai_dropped_count == 1
            # request_dropped_count is a separate counter -- must be unaffected.
            assert module.request_dropped_count == 0

            remaining_ids = []
            while not module._ai_queue.empty():
                _, record = module._ai_queue.get_nowait()
                remaining_ids.append(record["run_id"])
            assert remaining_ids == ["r2", "r3"]
        finally:
            await module.stop()

    async def test_flush_once_drains_ai_runs_and_tool_calls_into_storage(self, tmp_path):
        module = _make_module(tmp_path)
        await module.start()
        try:
            module.enqueue_ai_run({
                "run_id": "r1", "agent_name": "billing-agent", "model": "anthropic:claude-sonnet-5",
                "provider": "anthropic", "input_tokens": 10, "output_tokens": 5, "total_tokens": 15,
                "cost_usd": 0.01, "duration_ms": 100.0, "turns": 1, "tool_call_count": 0,
                "status": "completed", "error_code": None, "conversation_id": None, "user_id": None,
                "cached_input_tokens": 0, "thinking_tokens": 0, "thinking_cost_usd": None,
            })
            module.enqueue_ai_tool_call({
                "run_id": "r1", "tool_name": "Customer.list", "duration_ms": 20.0, "status": "completed",
            })

            await module._flush_once()

            run_rows = await module._storage._fetch_all("SELECT * FROM ai_runs")
            tool_rows = await module._storage._fetch_all("SELECT * FROM ai_tool_calls")
            assert len(run_rows) == 1
            assert run_rows[0]["run_id"] == "r1"
            assert len(tool_rows) == 1
            assert tool_rows[0]["tool_name"] == "Customer.list"

            # Queues drained -- a second flush with nothing new inserts nothing further.
            await module._flush_once()
            assert len(await module._storage._fetch_all("SELECT * FROM ai_runs")) == 1
        finally:
            await module.stop()


class TestRunRetention:
    async def test_calls_delete_older_than_and_enforce_size_cap_with_config_values(self, tmp_path):
        from unittest.mock import AsyncMock
        from kirak.monitoring.retention import run_retention

        module = _make_module(tmp_path, retention_days=3, max_db_size_mb=42)
        await module.start()
        try:
            module._storage.delete_older_than = AsyncMock()
            module._storage.enforce_size_cap = AsyncMock()

            before = time.time()
            await run_retention(module)

            module._storage.delete_older_than.assert_called_once()
            cutoff_ts = module._storage.delete_older_than.call_args[0][0]
            expected_cutoff = before - 3 * 24 * 60 * 60
            assert abs(cutoff_ts - expected_cutoff) < 5  # within a few seconds of "now"

            module._storage.enforce_size_cap.assert_called_once_with(42)
        finally:
            await module.stop()

    async def test_audit_events_are_kept_audit_retention_days(self, tmp_path):
        from unittest.mock import AsyncMock
        from kirak.monitoring.retention import run_retention

        module = _make_module(tmp_path, retention_days=3, audit_retention_days=30)
        await module.start()
        try:
            module._storage.delete_older_than = AsyncMock()
            module._storage.enforce_size_cap = AsyncMock()

            before = time.time()
            await run_retention(module)

            audit_cutoff = module._storage.delete_older_than.call_args.kwargs["audit_cutoff_ts"]
            assert abs(audit_cutoff - (before - 30 * 24 * 60 * 60)) < 5
        finally:
            await module.stop()

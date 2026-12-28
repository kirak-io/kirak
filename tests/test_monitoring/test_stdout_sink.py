# SPDX-License-Identifier: Apache-2.0
"""Tests for monitoring.sinks: records written to stdout as JSON lines, alone or with SQLite."""

import json
from datetime import datetime
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import kirak.core.base_module as base_module
from kirak.core.manifest import KirakManifest, MonitoringManifest
from kirak.kirak_instance import _register_exception_handlers
from kirak.monitoring.monitoring import MonitoringModule

INGESTION_KEY = "test-secret-key"

REQUEST = {
    "request_id": "r1", "method": "GET", "route": "/x", "path": "/x", "status_code": 200,
    "duration_ms": 1.0, "user_id": None, "req_bytes": None, "resp_bytes": None,
}


class FakeScheduler:
    def __init__(self):
        self.registered_crons = []

    def cron(self, expression):
        def decorator(func):
            self.registered_crons.append((expression, func))
            return func
        return decorator


class FakeKirak:
    def __init__(self, manifest, scheduler=None, enabled_modules=None):
        self.manifest = manifest
        self.db = None
        self.auth = None
        self.models = {}
        if scheduler is not None:
            self.scheduler = scheduler
        if enabled_modules is not None:
            self.enabled_modules = enabled_modules

    def on(self, model_name):
        raise AssertionError("no models, no step hooks")


def _make_module(tmp_path, sinks, scheduler=None, enabled_modules=None, **manifest_overrides):
    manifest_overrides.setdefault("db_path", str(tmp_path / "metrics.db"))
    manifest_overrides.setdefault("batch_interval_seconds", 3600)  # no auto-flush mid-test
    manifest = KirakManifest(monitoring=MonitoringManifest(sinks=sinks, **manifest_overrides))
    kirak = FakeKirak(manifest, scheduler=scheduler, enabled_modules=enabled_modules)
    return MonitoringModule(kirak_instance=kirak)


def _monitoring_lines(capfd):
    """The monitoring JSON lines written to stdout since the last read, parsed."""
    lines = []
    for line in capfd.readouterr().out.splitlines():
        if not line.startswith("{"):
            continue
        record = json.loads(line)
        if record.get("kirak") == "monitoring":
            lines.append(record)
    return lines


@pytest.fixture
async def stdout_only(tmp_path):
    module = _make_module(tmp_path, ["stdout"])
    await module.start()
    yield module
    await module.stop()


class TestConfig:
    def test_default_is_sqlite_only(self):
        assert MonitoringManifest().sinks == ["sqlite"]


class TestStdoutOnly:
    async def test_no_store_is_created(self, tmp_path, stdout_only):
        assert stdout_only._storage is None
        assert not (tmp_path / "metrics.db").exists()

    async def test_every_record_type_is_one_json_line(self, stdout_only, capfd):
        from kirak.monitoring.audit import emit_audit_event

        capfd.readouterr()
        stdout_only.enqueue(dict(REQUEST))
        stdout_only.enqueue_error({"request_id": "r1", "exception": "ValueError", "traceback": "tb"})
        stdout_only.enqueue_step({
            "request_id": "r1", "module": "posts", "step": "fetch", "duration_ms": 2.0,
            "status": "success", "cache_status": None, "db_duration_ms": 1.0, "provider_duration_ms": None,
        })
        stdout_only.enqueue_log({"request_id": "r1", "logger": "x", "level": "ERROR", "message": "m"})
        emit_audit_event("auth.login.failure", actor_email="a@example.com")
        stdout_only.enqueue_ai_run({"run_id": "run-1", "status": "completed"})
        stdout_only.enqueue_ai_tool_call({"run_id": "run-1", "tool_name": "Customer.list"})
        stdout_only.enqueue_mcp_call({"server": "s", "tool": "t", "status": "ok"})

        await stdout_only._flush_once()

        lines = _monitoring_lines(capfd)
        assert sorted(line["type"] for line in lines) == sorted([
            "http_requests", "request_errors", "request_steps", "logs",
            "audit_events", "ai_runs", "ai_tool_calls", "mcp_calls",
        ])
        [request] = [line for line in lines if line["type"] == "http_requests"]
        assert {k: request[k] for k in REQUEST} == REQUEST
        assert isinstance(request["created_at"], float)

    async def test_ts_is_utc_iso_of_created_at(self, stdout_only, capfd):
        capfd.readouterr()
        stdout_only.enqueue(dict(REQUEST))
        await stdout_only._flush_once()

        [line] = _monitoring_lines(capfd)
        assert line["ts"].endswith("Z")
        ts = datetime.fromisoformat(line["ts"][:-1] + "+00:00").timestamp()
        assert abs(ts - line["created_at"]) < 0.01

    async def test_one_line_per_record(self, stdout_only, capfd):
        capfd.readouterr()
        for i in range(3):
            stdout_only.enqueue({**REQUEST, "request_id": f"r{i}"})
        await stdout_only._flush_once()

        assert [line["request_id"] for line in _monitoring_lines(capfd)] == ["r0", "r1", "r2"]

    async def test_lines_are_ascii_and_any_value_is_serialized(self, stdout_only, capfd):
        capfd.readouterr()
        stdout_only.enqueue_log({"request_id": None, "logger": "x", "level": "ERROR", "message": "caf\xe9"})
        stdout_only.enqueue_ai_run({"run_id": "run-1", "cost_usd": Decimal("0.25")})
        await stdout_only._flush_once()

        out = capfd.readouterr().out
        assert out.isascii()
        by_type = {line["type"]: line for line in map(json.loads, out.splitlines())}
        assert by_type["logs"]["message"] == "caf\xe9"
        assert by_type["ai_runs"]["cost_usd"] == "0.25"

    async def test_log_capture_stays_on(self, stdout_only):
        import kirak.core.base_module as base_module_mod

        assert base_module_mod._log_sink is not None

    async def test_stop_drains_to_stdout(self, tmp_path, capfd):
        module = _make_module(tmp_path, ["stdout"])
        await module.start()
        capfd.readouterr()
        module.enqueue(dict(REQUEST))
        await module.stop()

        assert [line["request_id"] for line in _monitoring_lines(capfd)] == ["r1"]


class TestBothSinks:
    async def test_a_record_lands_in_both(self, tmp_path, capfd):
        module = _make_module(tmp_path, ["sqlite", "stdout"])
        await module.start()
        try:
            capfd.readouterr()
            module.enqueue(dict(REQUEST))
            await module._flush_once()

            rows = await module._storage._fetch_all("SELECT request_id FROM http_requests")
            assert [row["request_id"] for row in rows] == ["r1"]
            assert [line["request_id"] for line in _monitoring_lines(capfd)] == ["r1"]
        finally:
            await module.stop()

    async def test_sqlite_failure_still_writes_stdout(self, tmp_path, capfd):
        module = _make_module(tmp_path, ["sqlite", "stdout"])
        await module.start()
        try:
            async def disk_full(records):
                raise RuntimeError("disk full")

            module._storage.insert_requests = disk_full
            capfd.readouterr()
            module.enqueue(dict(REQUEST))
            await module._flush_once()  # must not raise: the failure is logged

            assert [line["request_id"] for line in _monitoring_lines(capfd)] == ["r1"]
        finally:
            await module.stop()

    async def test_stdout_failure_still_writes_sqlite(self, tmp_path):
        module = _make_module(tmp_path, ["sqlite", "stdout"])
        await module.start()
        try:
            async def broken_pipe(table, records):
                raise BrokenPipeError("stdout closed")

            module._stdout_sink.write = broken_pipe
            module.enqueue(dict(REQUEST))
            await module._flush_once()

            rows = await module._storage._fetch_all("SELECT request_id FROM http_requests")
            assert [row["request_id"] for row in rows] == ["r1"]
        finally:
            await module.stop()


class TestRetention:
    async def test_not_registered_without_sqlite(self, tmp_path):
        scheduler = FakeScheduler()
        module = _make_module(tmp_path, ["stdout"], scheduler=scheduler,
                              enabled_modules=["scheduler", "monitoring"])
        await module.start()
        try:
            assert scheduler.registered_crons == []
            assert module._retention_task is None
        finally:
            await module.stop()

    async def test_no_fallback_loop_without_sqlite(self, tmp_path):
        module = _make_module(tmp_path, ["stdout"], enabled_modules=["monitoring"])
        await module.start()
        try:
            assert module._retention_task is None
        finally:
            await module.stop()


class TestRouterWithoutSqlite:
    @pytest.fixture
    async def client(self, tmp_path, monkeypatch):
        monkeypatch.setenv("KIRAK_MONITORING_INGESTION_KEY", INGESTION_KEY)
        module = _make_module(tmp_path, ["stdout"])
        await module.start()
        app = FastAPI()
        _register_exception_handlers(app)
        app.include_router(module.router())
        yield TestClient(app)
        await module.stop()

    @pytest.mark.parametrize("method,path", [
        ("GET", "/summary"),
        ("GET", "/metrics"),
        ("GET", "/requests"),
        ("GET", "/requests/recent"),
        ("GET", "/trace/r1"),
        ("GET", "/ai/summary"),
        ("GET", "/mcp/calls"),
        ("GET", "/audit"),
    ])
    async def test_query_endpoints_answer_no_store_naming_the_setting(self, client, method, path):
        # 501, not 503: no store is a setting, so a client must not retry it
        response = client.request(method, path, headers={"Authorization": f"Bearer {INGESTION_KEY}"})
        assert response.status_code == 501
        body = response.json()
        assert body["error"] == "MONITORING_NO_STORE"
        assert "monitoring.sinks" in body["message"]

    async def test_alerts_evaluate_answers_no_store(self, client):
        response = client.post(
            "/alerts/evaluate",
            headers={"Authorization": f"Bearer {INGESTION_KEY}"},
            json={"checks": [{"id": "a", "metric": "health"}]},
        )
        assert response.status_code == 501
        assert response.json()["error"] == "MONITORING_NO_STORE"

    async def test_health_names_the_sinks_and_has_no_sqlite_fields(self, client):
        data = client.get("/health", headers={"Authorization": f"Bearer {INGESTION_KEY}"}).json()
        assert data["sinks"] == ["stdout"]
        assert data["sqlite_reachable"] is None
        assert data["db_size_bytes"] is None
        assert data["flush_running"] is True
        assert data["request_queue_depth"] == 0

    async def test_ping_still_works(self, client):
        assert client.get("/ping").status_code == 200


class TestHealthWithSqlite:
    async def test_health_names_the_default_sink(self, tmp_path, monkeypatch):
        monkeypatch.setenv("KIRAK_MONITORING_INGESTION_KEY", INGESTION_KEY)
        module = _make_module(tmp_path, ["sqlite"])
        await module.start()
        try:
            app = FastAPI()
            app.include_router(module.router())
            data = TestClient(app).get(
                "/health", headers={"Authorization": f"Bearer {INGESTION_KEY}"}
            ).json()
            assert data["sinks"] == ["sqlite"]
            assert data["sqlite_reachable"] is True
            assert isinstance(data["db_size_bytes"], int)
        finally:
            await module.stop()


class TestAppLogsOnStdout:
    """With log_output on stdout, the app's own lines already carry each captured log record,
    so the stdout sink leaves its logs lines out and every record is printed once."""

    @pytest.mark.parametrize("log_output", ["stdout", "both"])
    async def test_logs_lines_are_left_out(self, tmp_path, capfd, monkeypatch, log_output):
        monkeypatch.setattr(base_module, "_log_output", log_output)
        module = _make_module(tmp_path, ["stdout"])
        await module.start()
        try:
            capfd.readouterr()
            module.enqueue(dict(REQUEST))
            module.enqueue_log({"request_id": "r1", "logger": "x", "level": "ERROR", "message": "m"})
            await module._flush_once()

            assert [line["type"] for line in _monitoring_lines(capfd)] == ["http_requests"]
        finally:
            await module.stop()

    async def test_logs_lines_stay_with_file_output(self, tmp_path, capfd, monkeypatch):
        monkeypatch.setattr(base_module, "_log_output", "file")
        module = _make_module(tmp_path, ["stdout"])
        await module.start()
        try:
            capfd.readouterr()
            module.enqueue_log({"request_id": "r1", "logger": "x", "level": "ERROR", "message": "m"})
            await module._flush_once()

            assert [line["type"] for line in _monitoring_lines(capfd)] == ["logs"]
        finally:
            await module.stop()

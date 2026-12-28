# SPDX-License-Identifier: Apache-2.0
"""Tests for kirak/monitoring/router.py -- auth, endpoint shapes.

Mounted on a bare FastAPI() with just this router, no full
create_kirak_app() -- but MonitoringModule.start() IS called directly
(cheap, no DB connection needed) so endpoints have real SQLite storage
and queues to exercise, not just the "not started" 503 guard path.
"""

import platform
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kirak.core.manifest import KirakManifest, MonitoringManifest
from kirak.monitoring.monitoring import MonitoringModule

INGESTION_KEY = "test-secret-key"


class FakeKirak:
    def __init__(self, manifest):
        self.manifest = manifest
        self.db = None
        self.auth = None
        self.models = {}


def _build_monitoring(tmp_path, **manifest_overrides):
    manifest_overrides.setdefault("db_path", str(tmp_path / "metrics.db"))
    manifest_overrides.setdefault("batch_interval_seconds", 3600)
    manifest = KirakManifest(monitoring=MonitoringManifest(**manifest_overrides))
    return MonitoringModule(kirak_instance=FakeKirak(manifest))


@pytest.fixture
async def started_monitoring(tmp_path, monkeypatch):
    monkeypatch.setenv("KIRAK_MONITORING_INGESTION_KEY", INGESTION_KEY)
    monitoring = _build_monitoring(tmp_path)
    await monitoring.start()
    yield monitoring
    await monitoring.stop()


@pytest.fixture
async def client(started_monitoring):
    app = FastAPI()
    app.include_router(started_monitoring.router())
    return TestClient(app), started_monitoring


def _auth_header(token=INGESTION_KEY):
    return {"Authorization": f"Bearer {token}"}


class TestAuth:
    async def test_ping_requires_no_auth(self, client):
        test_client, _ = client
        response = test_client.get("/ping")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}

    async def test_health_without_header_is_401(self, client):
        test_client, _ = client
        response = test_client.get("/health")
        assert response.status_code == 401

    async def test_health_with_wrong_token_is_401(self, client):
        test_client, _ = client
        response = test_client.get("/health", headers=_auth_header("wrong-token"))
        assert response.status_code == 401

    async def test_missing_bearer_prefix_is_401(self, client):
        test_client, _ = client
        response = test_client.get("/health", headers={"Authorization": INGESTION_KEY})
        assert response.status_code == 401

    async def test_health_reports_a_replaced_store_as_unreachable(self, client):
        """/health said sqlite_reachable while every write went to a deleted file.
        It reports the problem; the flush loop (the only writer) reopens the store."""
        test_client, monitoring = client
        monitoring._storage._identity = (-1, -1)
        response = test_client.get("/health", headers=_auth_header())
        assert response.status_code == 200
        assert response.json()["sqlite_reachable"] is False

        await monitoring._flush_once()
        response = test_client.get("/health", headers=_auth_header())
        assert response.json()["sqlite_reachable"] is True

    async def test_non_ascii_token_is_401(self, client):
        """hmac.compare_digest refuses non-ASCII str (TypeError -> 500); a wrong
        token must answer 401 whatever characters it holds."""
        test_client, _ = client
        response = test_client.get(
            "/health", headers={"Authorization": "Bearer caf\xe9".encode("latin-1")}
        )
        assert response.status_code == 401

    async def test_health_with_correct_token_is_200(self, client):
        test_client, _ = client
        response = test_client.get("/health", headers=_auth_header())
        assert response.status_code == 200

    def test_missing_ingestion_key_configured_is_503(self, tmp_path, monkeypatch):
        monkeypatch.delenv("KIRAK_MONITORING_INGESTION_KEY", raising=False)
        monitoring = _build_monitoring(tmp_path)  # never started -- config checked before storage
        app = FastAPI()
        app.include_router(monitoring.router())
        test_client = TestClient(app)

        response = test_client.get("/health", headers=_auth_header("anything"))
        assert response.status_code == 503


class TestEndpointShapes:
    async def test_health_shape_with_no_traffic_yet(self, client):
        test_client, monitoring = client
        response = test_client.get("/health", headers=_auth_header())
        data = response.json()
        assert data["sqlite_reachable"] is True
        assert data["request_queue_depth"] == 0
        assert data["log_queue_depth"] == 0
        assert data["request_dropped_count"] == 0
        assert data["log_dropped_count"] == 0
        assert data["ai_queue_depth"] == 0
        assert data["ai_dropped_count"] == 0
        assert data["audit_queue_depth"] == 0
        assert data["audit_dropped_count"] == 0
        assert data["flush_running"] is True
        assert isinstance(data["db_size_bytes"], int)
        assert data["max_db_size_mb"] == monitoring.config.max_db_size_mb
        assert data["python_version"] == platform.python_version()

    async def test_health_shows_queued_audit_events(self, client):
        from kirak.monitoring.audit import emit_audit_event

        test_client, _ = client
        emit_audit_event("auth.login.failure", actor_email="a@example.com")
        data = test_client.get("/health", headers=_auth_header()).json()
        assert data["audit_queue_depth"] == 1

    async def test_health_shows_a_stopped_flush_task(self, client):
        """Nothing is written once the flush task has ended;
        /health has to say so."""
        test_client, monitoring = client
        monitoring._flush_task.cancel()
        try:
            await monitoring._flush_task
        except BaseException:
            pass
        data = test_client.get("/health", headers=_auth_header()).json()
        assert data["flush_running"] is False

    async def test_router_builds_without_deprecation_warnings(self, client):
        """Body(example=...) is deprecated in FastAPI and warned on every router build."""
        import warnings

        _, monitoring = client
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            monitoring.router()
        assert [str(w.message) for w in caught if issubclass(w.category, DeprecationWarning)] == []

    async def test_metrics_is_openmetrics_text(self, client):
        test_client, _ = client
        response = test_client.get("/metrics", headers=_auth_header())
        assert response.status_code == 200
        # The OpenMetrics media type, so a scraper that negotiates by it reads the format right.
        assert response.headers["content-type"].startswith("application/openmetrics-text; version=1.0.0")
        body = response.text
        assert body.strip().endswith("# EOF")
        assert "kirak_http_requests_in_window 0" in body

    async def test_metrics_window_count_is_a_gauge_not_a_counter(self, client):
        """kirak_http_requests_total was typed `counter` but counts a moving window, so it
        goes down and Prometheus rate() reads every drop as a reset. OpenMetrics
        also reserves the _total suffix for counters."""
        test_client, monitoring = client
        for i in range(3):
            monitoring.enqueue({"request_id": f"r{i}", "method": "GET", "route": "/x", "path": "/x",
                                "status_code": 200, "duration_ms": 1.0, "user_id": None,
                                "req_bytes": None, "resp_bytes": None})
        await monitoring._flush_once()

        body = test_client.get("/metrics", headers=_auth_header()).text
        types = dict(
            line.split(" ")[2:4] for line in body.splitlines() if line.startswith("# TYPE ")
        )
        assert types["kirak_http_requests_in_window"] == "gauge"
        assert "counter" not in types.values()
        assert not [name for name in types if name.endswith("_total")]
        assert "kirak_http_requests_in_window 3" in body

    async def test_summary_default_window(self, client):
        test_client, _ = client
        response = test_client.get("/summary", headers=_auth_header())
        assert response.json() == {
            "window_seconds": 300, "request_count": 0, "rps": 0.0, "rps_change_pct": None,
            "error_rate": 0.0, "error_count": 0, "error_rate_change_pp": None,
            "p50_duration_ms": 0.0, "p95_duration_ms": 0.0, "p99_duration_ms": 0.0,
            "p95_change_pct": None,
        }

    async def test_summary_custom_window(self, client):
        test_client, _ = client
        response = test_client.get("/summary?window_seconds=60", headers=_auth_header())
        assert response.json()["window_seconds"] == 60

    async def test_summary_reflects_real_data(self, client):
        test_client, monitoring = client
        monitoring.enqueue({"request_id": "r1", "method": "GET", "route": "/x", "path": "/x",
                            "status_code": 500, "duration_ms": 5.0, "user_id": None,
                            "req_bytes": None, "resp_bytes": None})
        await monitoring._flush_once()

        response = test_client.get("/summary", headers=_auth_header())
        data = response.json()
        assert data["request_count"] == 1
        assert data["error_rate"] == 1.0
        assert data["p95_duration_ms"] == 5.0

    async def test_requests_default_window(self, client):
        test_client, _ = client
        response = test_client.get("/requests", headers=_auth_header())
        assert response.json() == {"window_seconds": 300, "routes": []}

    async def test_requests_reflects_real_data(self, client):
        test_client, monitoring = client
        monitoring.enqueue({"request_id": "r1", "method": "GET", "route": "/x", "path": "/x",
                            "status_code": 200, "duration_ms": 4.0, "user_id": None,
                            "req_bytes": None, "resp_bytes": None})
        monitoring.enqueue({"request_id": "r2", "method": "GET", "route": "/x", "path": "/x",
                            "status_code": 500, "duration_ms": 6.0, "user_id": None,
                            "req_bytes": None, "resp_bytes": None})
        await monitoring._flush_once()

        response = test_client.get("/requests", headers=_auth_header())
        routes = response.json()["routes"]
        assert len(routes) == 1
        assert routes[0]["route"] == "/x"
        assert routes[0]["method"] == "GET"
        assert routes[0]["request_count"] == 2
        assert routes[0]["error_count"] == 1
        assert routes[0]["avg_duration_ms"] == 5.0

    async def test_timeseries_default_window(self, client):
        test_client, _ = client
        response = test_client.get("/requests/timeseries", headers=_auth_header())
        data = response.json()
        assert data["window_seconds"] == 300
        assert data["bucket_seconds"] == 10
        assert len(data["buckets"]) == 30

    async def test_timeseries_custom_bucket_seconds(self, client):
        test_client, _ = client
        response = test_client.get(
            "/requests/timeseries?window_seconds=60&bucket_seconds=10", headers=_auth_header()
        )
        data = response.json()
        assert data["bucket_seconds"] == 10
        assert len(data["buckets"]) == 6

    async def test_timeseries_allows_up_to_the_bucket_limit(self, client):
        from kirak.monitoring.router import MAX_TIMESERIES_BUCKETS

        test_client, _ = client
        response = test_client.get(
            f"/requests/timeseries?window_seconds={MAX_TIMESERIES_BUCKETS}&bucket_seconds=1",
            headers=_auth_header(),
        )
        assert response.status_code == 200
        assert len(response.json()["buckets"]) == MAX_TIMESERIES_BUCKETS

    @pytest.mark.parametrize("path", ["/requests/timeseries", "/ai/cost-timeseries"])
    @pytest.mark.parametrize("window_seconds", [1001, 1_000_000_000])
    async def test_timeseries_over_the_bucket_limit_is_rejected(self, client, path, window_seconds):
        """window_seconds / bucket_seconds sized an in-memory list with no cap: one
        request with window_seconds=1e9&bucket_seconds=1 tried to build a billion buckets."""
        test_client, _ = client
        response = test_client.get(
            f"{path}?window_seconds={window_seconds}&bucket_seconds=1", headers=_auth_header()
        )
        assert response.status_code == 422
        assert "bucket_seconds" in response.text

    async def test_timeseries_huge_window_with_default_buckets_still_works(self, client):
        test_client, _ = client
        response = test_client.get(
            "/requests/timeseries?window_seconds=1000000000", headers=_auth_header()
        )
        assert response.status_code == 200
        assert len(response.json()["buckets"]) <= 31

    async def test_timeseries_reflects_real_data(self, client):
        test_client, monitoring = client
        monitoring.enqueue({"request_id": "r1", "method": "GET", "route": "/x", "path": "/x",
                            "status_code": 200, "duration_ms": 4.0, "user_id": None,
                            "req_bytes": None, "resp_bytes": None})
        await monitoring._flush_once()

        response = test_client.get("/requests/timeseries?window_seconds=60", headers=_auth_header())
        buckets = response.json()["buckets"]
        assert sum(b["request_count"] for b in buckets) == 1

    async def test_latency_histogram_default_window(self, client):
        test_client, _ = client
        response = test_client.get("/requests/latency-histogram", headers=_auth_header())
        data = response.json()
        assert data["window_seconds"] == 300
        assert data["total_count"] == 0
        assert len(data["buckets"]) == 11

    async def test_latency_histogram_reflects_real_data(self, client):
        test_client, monitoring = client
        monitoring.enqueue({"request_id": "r1", "method": "GET", "route": "/x", "path": "/x",
                            "status_code": 200, "duration_ms": 30.0, "user_id": None,
                            "req_bytes": None, "resp_bytes": None})
        await monitoring._flush_once()

        response = test_client.get("/requests/latency-histogram", headers=_auth_header())
        data = response.json()
        assert data["total_count"] == 1
        assert sum(b["count"] for b in data["buckets"]) == 1

    async def test_recent_requests_default_window(self, client):
        test_client, _ = client
        response = test_client.get("/requests/recent", headers=_auth_header())
        assert response.json() == {"window_seconds": 300, "requests": []}

    async def test_recent_requests_reflects_real_data(self, client):
        test_client, monitoring = client
        monitoring.enqueue({"request_id": "r1", "method": "GET", "route": "/x", "path": "/x",
                            "status_code": 200, "duration_ms": 4.0, "user_id": None,
                            "req_bytes": None, "resp_bytes": None})
        monitoring.enqueue({"request_id": "r2", "method": "GET", "route": "/x", "path": "/x",
                            "status_code": 401, "duration_ms": 6.0, "user_id": None,
                            "req_bytes": None, "resp_bytes": None})
        await monitoring._flush_once()

        response = test_client.get("/requests/recent", headers=_auth_header())
        requests_ = response.json()["requests"]
        assert len(requests_) == 2

    async def test_recent_requests_status_filter(self, client):
        test_client, monitoring = client
        monitoring.enqueue({"request_id": "r1", "method": "GET", "route": "/x", "path": "/x",
                            "status_code": 200, "duration_ms": 4.0, "user_id": None,
                            "req_bytes": None, "resp_bytes": None})
        monitoring.enqueue({"request_id": "r2", "method": "GET", "route": "/x", "path": "/x",
                            "status_code": 401, "duration_ms": 6.0, "user_id": None,
                            "req_bytes": None, "resp_bytes": None})
        await monitoring._flush_once()

        response = test_client.get("/requests/recent?status=4xx", headers=_auth_header())
        requests_ = response.json()["requests"]
        assert len(requests_) == 1
        assert requests_[0]["request_id"] == "r2"

    async def test_recent_requests_invalid_status_is_422(self, client):
        test_client, _ = client
        response = test_client.get("/requests/recent?status=bogus", headers=_auth_header())
        assert response.status_code == 422

    async def test_recent_requests_limit_query_param(self, client):
        test_client, _ = client
        response = test_client.get("/requests/recent?limit=5", headers=_auth_header())
        assert response.status_code == 200

    async def test_trace_unknown_id_returns_empty_shape(self, client):
        test_client, _ = client
        response = test_client.get("/trace/does-not-exist", headers=_auth_header())
        assert response.status_code == 200
        assert response.json() == {"request": None, "steps": [], "errors": [], "logs": []}

    async def test_trace_merges_real_data(self, client):
        test_client, monitoring = client
        monitoring.enqueue({"request_id": "r1", "method": "GET", "route": "/x", "path": "/x",
                            "status_code": 200, "duration_ms": 1.0, "user_id": None,
                            "req_bytes": None, "resp_bytes": None})
        monitoring.enqueue_error({"request_id": "r1", "exception": "ValueError", "traceback": "tb"})
        await monitoring._flush_once()

        response = test_client.get("/trace/r1", headers=_auth_header())
        data = response.json()
        assert data["request"]["request_id"] == "r1"
        assert len(data["errors"]) == 1
        assert data["errors"][0]["exception"] == "ValueError"


def _enqueue_ai_run(monitoring, **overrides):
    record = {
        "run_id": "run-1", "agent_name": "billing-agent", "model": "anthropic:claude-sonnet-5",
        "provider": "anthropic", "input_tokens": 100, "output_tokens": 50, "total_tokens": 150,
        "cost_usd": 0.01, "duration_ms": 500.0, "turns": 1, "tool_call_count": 0,
        "status": "completed", "error_code": None, "conversation_id": None, "user_id": None,
        "cached_input_tokens": 0, "thinking_tokens": 0, "thinking_cost_usd": None,
    }
    record.update(overrides)
    monitoring.enqueue_ai_run(record)


class TestAIEndpoints:
    async def test_ai_summary_default_window(self, client):
        test_client, _ = client
        response = test_client.get("/ai/summary", headers=_auth_header())
        data = response.json()
        assert data["window_seconds"] == 300
        assert data["run_count"] == 0

    async def test_ai_summary_reflects_real_data(self, client):
        test_client, monitoring = client
        _enqueue_ai_run(monitoring)
        await monitoring._flush_once()

        response = test_client.get("/ai/summary", headers=_auth_header())
        data = response.json()
        assert data["run_count"] == 1
        assert data["total_cost_usd"] == 0.01

    async def test_ai_cost_timeseries_default_window(self, client):
        test_client, _ = client
        response = test_client.get("/ai/cost-timeseries", headers=_auth_header())
        data = response.json()
        assert data["window_seconds"] == 300
        assert len(data["buckets"]) == 30

    async def test_ai_agents_reflects_real_data(self, client):
        test_client, monitoring = client
        _enqueue_ai_run(monitoring, agent_name="billing-agent")
        await monitoring._flush_once()

        response = test_client.get("/ai/agents", headers=_auth_header())
        agents = response.json()["agents"]
        assert len(agents) == 1
        assert agents[0]["agent_name"] == "billing-agent"

    async def test_ai_models_reflects_real_data(self, client):
        test_client, monitoring = client
        _enqueue_ai_run(monitoring, model="anthropic:claude-sonnet-5", provider="anthropic")
        await monitoring._flush_once()

        response = test_client.get("/ai/models", headers=_auth_header())
        models = response.json()["models"]
        assert len(models) == 1
        assert models[0]["model"] == "anthropic:claude-sonnet-5"

    async def test_ai_tools_reflects_real_data(self, client):
        test_client, monitoring = client
        monitoring.enqueue_ai_tool_call({
            "run_id": "run-1", "tool_name": "Customer.list", "duration_ms": 20.0, "status": "completed",
        })
        await monitoring._flush_once()

        response = test_client.get("/ai/tools", headers=_auth_header())
        tools = response.json()["tools"]
        assert len(tools) == 1
        assert tools[0]["tool_name"] == "Customer.list"

    async def test_ai_runs_default_window(self, client):
        test_client, _ = client
        response = test_client.get("/ai/runs", headers=_auth_header())
        assert response.json() == {"window_seconds": 300, "runs": []}

    async def test_ai_runs_status_filter(self, client):
        test_client, monitoring = client
        _enqueue_ai_run(monitoring, run_id="r1", status="completed")
        _enqueue_ai_run(monitoring, run_id="r2", status="failed")
        await monitoring._flush_once()

        response = test_client.get("/ai/runs?status=failed", headers=_auth_header())
        runs = response.json()["runs"]
        assert len(runs) == 1
        assert runs[0]["run_id"] == "r2"

    async def test_ai_runs_invalid_status_is_422(self, client):
        test_client, _ = client
        response = test_client.get("/ai/runs?status=bogus", headers=_auth_header())
        assert response.status_code == 422

    async def test_ai_run_detail_reflects_real_data(self, client):
        test_client, monitoring = client
        _enqueue_ai_run(monitoring, run_id="run-x")
        monitoring.enqueue_ai_tool_call({
            "run_id": "run-x", "tool_name": "Customer.list", "duration_ms": 20.0, "status": "completed",
        })
        await monitoring._flush_once()

        response = test_client.get("/ai/runs/run-x", headers=_auth_header())
        data = response.json()
        assert data["run"]["run_id"] == "run-x"
        assert len(data["tool_calls"]) == 1

    async def test_ai_run_detail_unknown_id_returns_none_row(self, client):
        test_client, _ = client
        response = test_client.get("/ai/runs/does-not-exist", headers=_auth_header())
        assert response.status_code == 200
        assert response.json() == {"run": None, "tool_calls": []}


class TestAuditEndpoint:
    async def test_requires_auth(self, client):
        test_client, _ = client
        assert test_client.get("/audit").status_code == 401

    async def test_default_window_and_empty(self, client):
        test_client, _ = client
        response = test_client.get("/audit", headers=_auth_header())
        assert response.json() == {"window_seconds": 300, "events": []}

    async def test_reflects_emitted_events(self, client):
        from kirak.monitoring.audit import emit_audit_event

        test_client, monitoring = client
        emit_audit_event("auth.login.failure", actor_email="a@example.com", ip_address="10.0.0.1",
                         metadata={"reason": "wrong_password"})
        emit_audit_event("auth.api_key.created", actor_id="7", metadata={"key_prefix": "kirak_ab"})
        await monitoring._flush_once()

        events = test_client.get("/audit", headers=_auth_header()).json()["events"]

        assert [e["event_type"] for e in events] == ["auth.api_key.created", "auth.login.failure"]
        assert events[1]["metadata"] == {"reason": "wrong_password"}
        assert events[1]["ip_address"] == "10.0.0.1"

    async def test_event_type_and_limit(self, client):
        from kirak.monitoring.audit import emit_audit_event

        test_client, monitoring = client
        for _ in range(3):
            emit_audit_event("auth.login.success", actor_id="1")
        emit_audit_event("integrations.connected", actor_id="1")
        await monitoring._flush_once()

        response = test_client.get("/audit?event_type=auth.login&limit=2", headers=_auth_header())

        assert [e["event_type"] for e in response.json()["events"]] == ["auth.login.success"] * 2

    async def test_before_pages_to_older_events(self, client):
        test_client, monitoring = client
        await monitoring._storage.insert_audit_events([
            {"event_type": "auth.login.success", "actor_id": "1", "actor_email": None, "ip_address": None,
             "user_agent": None, "metadata": None, "created_at": time.time() - age} for age in (10, 20, 30)
        ])
        newest = test_client.get("/audit?limit=1", headers=_auth_header()).json()["events"][0]

        response = test_client.get(f"/audit?before={newest['created_at']}", headers=_auth_header())

        assert len(response.json()["events"]) == 2

    async def test_limit_over_200_is_422(self, client):
        test_client, _ = client
        assert test_client.get("/audit?limit=201", headers=_auth_header()).status_code == 422


class TestAlertsEvaluate:
    async def test_requires_auth(self, client):
        test_client, _ = client
        response = test_client.post("/alerts/evaluate", json={"checks": []})
        assert response.status_code == 401

    async def test_empty_checks_list_is_422(self, client):
        test_client, _ = client
        response = test_client.post("/alerts/evaluate", json={"checks": []}, headers=_auth_header())
        assert response.status_code == 422

    async def test_missing_checks_key_is_422(self, client):
        test_client, _ = client
        response = test_client.post("/alerts/evaluate", json={}, headers=_auth_header())
        assert response.status_code == 422

    async def test_unsupported_metric_is_422(self, client):
        test_client, _ = client
        response = test_client.post(
            "/alerts/evaluate",
            json={"checks": [{"id": "r1", "metric": "cpu_pct", "op": "gt", "value": 80, "window_seconds": 60}]},
            headers=_auth_header(),
        )
        assert response.status_code == 422

    async def test_red_check_missing_op_is_422(self, client):
        test_client, _ = client
        response = test_client.post(
            "/alerts/evaluate",
            json={"checks": [{"id": "r1", "metric": "5xx_rate", "value": 10, "window_seconds": 60}]},
            headers=_auth_header(),
        )
        assert response.status_code == 422

    @pytest.mark.parametrize("bad, field", [
        ({"value": "0.05"}, "value"),
        ({"value": True}, "value"),
        ({"value": [1]}, "value"),
        ({"window_seconds": "300"}, "window_seconds"),
        ({"window_seconds": -60}, "window_seconds"),
        ({"window_seconds": True}, "window_seconds"),
        ({"routes": "posts"}, "routes"),
        ({"routes": ["posts", 5]}, "routes"),
    ])
    async def test_wrongly_typed_check_field_is_422(self, client, bad, field):
        """A check with a field of the wrong type crashed evaluation with a 500."""
        test_client, _ = client
        check = {"id": "r1", "metric": "5xx_rate", "op": "gt", "value": 0.05, "window_seconds": 60, **bad}
        response = test_client.post("/alerts/evaluate", json={"checks": [check]}, headers=_auth_header())
        assert response.status_code == 422
        assert field in response.json()["detail"]

    async def test_check_that_is_not_an_object_is_422(self, client):
        test_client, _ = client
        response = test_client.post("/alerts/evaluate", json={"checks": ["5xx_rate"]}, headers=_auth_header())
        assert response.status_code == 422

    async def test_well_typed_check_with_routes_and_float_window_is_200(self, client):
        test_client, _ = client
        check = {"id": "r1", "metric": "5xx_rate", "op": "gt", "value": 0, "window_seconds": 60.0, "routes": ["posts"]}
        response = test_client.post("/alerts/evaluate", json={"checks": [check]}, headers=_auth_header())
        assert response.status_code == 200

    async def test_health_check_needs_no_op_or_window(self, client):
        test_client, _ = client
        response = test_client.post(
            "/alerts/evaluate",
            json={"checks": [{"id": "r1", "metric": "health"}]},
            headers=_auth_header(),
        )
        assert response.status_code == 200
        assert response.json() == {
            "results": [{"id": "r1", "breaching": False, "value": None, "sample_count": None}]
        }

    async def test_breaching_5xx_rate_check(self, client):
        test_client, monitoring = client
        monitoring.enqueue({"request_id": "r1", "method": "GET", "route": "/x", "path": "/x",
                            "status_code": 500, "duration_ms": 1.0, "user_id": None,
                            "req_bytes": None, "resp_bytes": None})
        await monitoring._flush_once()

        response = test_client.post(
            "/alerts/evaluate",
            json={"checks": [{"id": "r1", "metric": "5xx_rate", "op": "gt", "value": 0.1, "window_seconds": 300}]},
            headers=_auth_header(),
        )
        assert response.status_code == 200
        result = response.json()["results"][0]
        assert result["id"] == "r1"
        assert result["breaching"] is True
        assert result["value"] == 1.0
        assert result["sample_count"] == 1

    async def test_non_breaching_check_stays_false(self, client):
        test_client, monitoring = client
        monitoring.enqueue({"request_id": "r1", "method": "GET", "route": "/x", "path": "/x",
                            "status_code": 200, "duration_ms": 1.0, "user_id": None,
                            "req_bytes": None, "resp_bytes": None})
        await monitoring._flush_once()

        response = test_client.post(
            "/alerts/evaluate",
            json={"checks": [{"id": "r1", "metric": "5xx_rate", "op": "gt", "value": 0.1, "window_seconds": 300}]},
            headers=_auth_header(),
        )
        result = response.json()["results"][0]
        assert result["breaching"] is False
        assert result["value"] == 0.0

    async def test_batch_evaluates_every_check_in_one_call(self, client):
        test_client, monitoring = client
        monitoring.enqueue({"request_id": "r1", "method": "GET", "route": "/x", "path": "/x",
                            "status_code": 500, "duration_ms": 900.0, "user_id": None,
                            "req_bytes": None, "resp_bytes": None})
        await monitoring._flush_once()

        response = test_client.post(
            "/alerts/evaluate",
            json={"checks": [
                {"id": "rule_5xx", "metric": "5xx_rate", "op": "gt", "value": 0.1, "window_seconds": 300},
                {"id": "rule_latency", "metric": "p95_latency", "op": "gt", "value": 800, "window_seconds": 300},
                {"id": "rule_health", "metric": "health"},
            ]},
            headers=_auth_header(),
        )
        results = {r["id"]: r for r in response.json()["results"]}
        assert results["rule_5xx"]["breaching"] is True
        assert results["rule_latency"]["breaching"] is True
        assert results["rule_health"]["breaching"] is False

    async def test_route_filter_scopes_to_matching_model(self, client):
        test_client, monitoring = client
        monitoring.enqueue({"request_id": "p1", "method": "GET", "route": "/{model_name}/fetch",
                            "path": "/posts/fetch", "status_code": 500, "duration_ms": 1.0,
                            "user_id": None, "req_bytes": None, "resp_bytes": None})
        monitoring.enqueue({"request_id": "o1", "method": "GET", "route": "/{model_name}/fetch",
                            "path": "/orders/fetch", "status_code": 200, "duration_ms": 1.0,
                            "user_id": None, "req_bytes": None, "resp_bytes": None})
        await monitoring._flush_once()

        response = test_client.post(
            "/alerts/evaluate",
            json={"checks": [{"id": "r1", "metric": "5xx_rate", "op": "gt", "value": 0.1,
                              "window_seconds": 300, "routes": ["orders"]}]},
            headers=_auth_header(),
        )
        result = response.json()["results"][0]
        # Only /orders/fetch (a 200) is in scope -- the /posts/fetch 500 is excluded.
        assert result["value"] == 0.0
        assert result["sample_count"] == 1

    async def test_503_when_not_started(self, tmp_path, monkeypatch):
        monkeypatch.setenv("KIRAK_MONITORING_INGESTION_KEY", INGESTION_KEY)
        monitoring = _build_monitoring(tmp_path)  # deliberately never started
        app = FastAPI()
        app.include_router(monitoring.router())
        test_client = TestClient(app)

        response = test_client.post(
            "/alerts/evaluate",
            json={"checks": [{"id": "r1", "metric": "health"}]},
            headers=_auth_header(),
        )
        assert response.status_code == 503


class TestStorageNotInitialized:
    def _unstarted_client(self, tmp_path, monkeypatch):
        monkeypatch.setenv("KIRAK_MONITORING_INGESTION_KEY", INGESTION_KEY)
        monitoring = _build_monitoring(tmp_path)  # deliberately never started
        app = FastAPI()
        app.include_router(monitoring.router())
        return TestClient(app)

    def test_metrics_503_when_not_started(self, tmp_path, monkeypatch):
        test_client = self._unstarted_client(tmp_path, monkeypatch)
        response = test_client.get("/metrics", headers=_auth_header())
        assert response.status_code == 503

    def test_summary_503_when_not_started(self, tmp_path, monkeypatch):
        test_client = self._unstarted_client(tmp_path, monkeypatch)
        response = test_client.get("/summary", headers=_auth_header())
        assert response.status_code == 503

    def test_trace_503_when_not_started(self, tmp_path, monkeypatch):
        test_client = self._unstarted_client(tmp_path, monkeypatch)
        response = test_client.get("/trace/r1", headers=_auth_header())
        assert response.status_code == 503

    def test_requests_503_when_not_started(self, tmp_path, monkeypatch):
        test_client = self._unstarted_client(tmp_path, monkeypatch)
        response = test_client.get("/requests", headers=_auth_header())
        assert response.status_code == 503

    def test_recent_requests_503_when_not_started(self, tmp_path, monkeypatch):
        test_client = self._unstarted_client(tmp_path, monkeypatch)
        response = test_client.get("/requests/recent", headers=_auth_header())
        assert response.status_code == 503

    def test_audit_503_when_not_started(self, tmp_path, monkeypatch):
        test_client = self._unstarted_client(tmp_path, monkeypatch)
        response = test_client.get("/audit", headers=_auth_header())
        assert response.status_code == 503

    def test_ai_summary_503_when_not_started(self, tmp_path, monkeypatch):
        test_client = self._unstarted_client(tmp_path, monkeypatch)
        response = test_client.get("/ai/summary", headers=_auth_header())
        assert response.status_code == 503

    def test_health_reports_unreachable_when_not_started(self, tmp_path, monkeypatch):
        test_client = self._unstarted_client(tmp_path, monkeypatch)
        response = test_client.get("/health", headers=_auth_header())
        assert response.status_code == 200
        assert response.json()["sqlite_reachable"] is False
        assert response.json()["db_size_bytes"] == 0
        assert response.json()["flush_running"] is False
        assert response.json()["audit_queue_depth"] == 0

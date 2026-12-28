# SPDX-License-Identifier: Apache-2.0
"""Live tools of the dev MCP server: the monitoring store, kirak.log and the app's /docs."""
import json
import sqlite3
import time

import httpx
import pytest

from kirak.cli.mcp_dev import live
from kirak.monitoring.storage import _SCHEMA_STATEMENTS

NOW = time.time()


def _codes(problems):
    return [p.code for p in problems]


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text(json.dumps({"database": {"name": "x"}}), encoding="utf-8")
    return root


def _store(root, path="var/kirak/metrics.db"):
    db = root / path
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    for statement in _SCHEMA_STATEMENTS:
        conn.execute(statement)
    rows = [
        ("r-ok", "GET", "/posts/fetch", "posts/fetch", 200, 12.0, NOW - 30),
        ("r-fail", "POST", "/posts/create", "posts/create", 500, 480.0, NOW - 20),
        ("r-miss", "GET", "/tags/fetch", "tags/fetch", 404, 5.0, NOW - 10),
        ("r-old", "GET", "/posts/fetch", "posts/fetch", 200, 3.0, NOW - 7200),
    ]
    conn.executemany("INSERT INTO http_requests (request_id, method, path, route, status_code, duration_ms, "
                     "user_id, created_at) VALUES (?, ?, ?, ?, ?, ?, '7', ?)", rows)
    conn.execute("INSERT INTO request_steps (request_id, module, step, duration_ms, status, created_at) "
                 "VALUES ('r-fail', 'posts', 'create', 470.0, 'error', ?)", (NOW - 20,))
    conn.execute("INSERT INTO request_errors (request_id, exception, traceback, created_at) "
                 "VALUES ('r-fail', 'KeyError: title', 'Traceback ...\nKeyError: title', ?)", (NOW - 20,))
    conn.execute("INSERT INTO logs (request_id, logger, level, message, created_at) "
                 "VALUES ('r-fail', 'kirak.hooks', 'ERROR', 'hook failed', ?)", (NOW - 20,))
    conn.execute("INSERT INTO ai_runs (run_id, agent_name, model, total_tokens, cost_usd, status, created_at) "
                 "VALUES ('run-1', 'support', 'openai:gpt-4o-mini', 900, 0.001, 'success', ?)", (NOW - 15,))
    conn.execute("INSERT INTO ai_tool_calls (run_id, tool_name, duration_ms, status, created_at) "
                 "VALUES ('run-1', 'search_knowledge_base', 40.0, 'success', ?)", (NOW - 14,))
    conn.commit()
    conn.close()


def _log(root, path="logs"):
    directory = root / path
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "kirak.log").write_text(
        "2026-09-26 10:00:00,001 - [r-ok] - kirak.crud - INFO - [user:7] - fetched posts\n"
        "2026-09-26 10:00:01,002 - [r-fail] - kirak.hooks - ERROR - [user:7] - hook failed password=hunter22\n"
        "Traceback (most recent call last):\n"
        "  File \"hooks/post_hooks.py\", line 4, in after_create\n"
        "KeyError: 'title'\n"
        "2026-09-26 10:00:02,003 - [-] - kirak - WARNING - [user:-] - slow startup\n",
        encoding="utf-8",
    )


class TestRecentErrors:
    def test_from_the_monitoring_store_with_the_request(self, project):
        _store(project)
        data, problems = live.recent_errors(project)
        assert problems == [] and data["source"] == "monitoring"
        [err] = data["errors"]
        assert (err["request_id"], err["method"], err["path"], err["status_code"]) == ("r-fail", "POST", "/posts/create", 500)
        assert "KeyError" in err["traceback"]

    def test_falls_back_to_the_log_with_a_warning(self, project):
        _log(project)
        data, problems = live.recent_errors(project)
        assert _codes(problems) == ["no_monitoring_store"] and problems[0].severity == "warning"
        assert data["source"] == "log"
        [err] = data["errors"]
        assert err["request_id"] == "r-fail" and "KeyError: 'title'" in err["message"]
        assert "hunter22" not in err["message"]  # redacted

    def test_neither_store_nor_log(self, project):
        data, problems = live.recent_errors(project)
        assert data is None and "no_log_file" in _codes(problems)

    def test_says_when_app_logs_go_to_stdout(self, project):
        """A kirak.log left by an earlier run is not read: nothing writes to it any more."""
        (project / "kirak.json").write_text(
            json.dumps({"database": {"name": "x"}, "log_output": "stdout"}), encoding="utf-8")
        _log(project)
        data, problems = live.recent_errors(project)
        assert data is None and "no_log_file" in _codes(problems)
        [problem] = [p for p in problems if p.code == "no_log_file"]
        assert "stdout" in problem.message and "log_output" in problem.message


class TestRecentRequests:
    def test_window_filters_and_order(self, project):
        _store(project)
        ids = lambda **kw: [r["request_id"] for r in live.recent_requests(project, **kw)[0]["requests"]]
        assert ids() == ["r-miss", "r-fail", "r-ok"]  # newest first, r-old outside the hour
        assert ids(status="5xx") == ["r-fail"]
        assert ids(status="404") == ["r-miss"]
        assert ids(route="posts") == ["r-fail", "r-ok"]
        assert ids(slowest=True)[0] == "r-fail"
        assert ids(minutes=180) == ["r-miss", "r-fail", "r-ok", "r-old"]
        assert ids(limit=1) == ["r-miss"]

    def test_needs_monitoring(self, project):
        data, problems = live.recent_requests(project)
        assert data is None and _codes(problems) == ["no_monitoring_store"] and problems[0].severity == "error"

    def test_says_when_sqlite_is_not_a_sink(self, project):
        """With monitoring on but writing to stdout only, "enable the monitoring module" is wrong."""
        (project / "kirak.json").write_text(json.dumps({
            "database": {"name": "x"}, "modules": ["monitoring"], "monitoring": {"sinks": ["stdout"]},
        }), encoding="utf-8")
        _, problems = live.recent_requests(project)
        assert _codes(problems) == ["no_monitoring_store"]
        assert "sinks" in problems[0].message
        assert "enable the monitoring module" not in problems[0].message


class TestRequestTrace:
    def test_from_the_monitoring_store(self, project):
        _store(project)
        data, _ = live.request_trace(project, "r-fail")
        assert data["request"]["status_code"] == 500
        assert [s["step"] for s in data["steps"]] == ["create"]
        assert data["errors"][0]["exception"] == "KeyError: title"
        assert data["logs"][0]["message"] == "hook failed"

    def test_from_the_log(self, project):
        _log(project)
        data, _ = live.request_trace(project, "r-fail")
        assert data["source"] == "log" and len(data["logs"]) == 1

    def test_unknown_request(self, project):
        _store(project)
        assert _codes(live.request_trace(project, "nope")[1]) == ["request_not_found"]


def test_recent_agent_runs(project):
    _store(project)
    data, _ = live.recent_agent_runs(project)
    [run] = data["runs"]
    assert (run["agent_name"], run["total_tokens"]) == ("support", 900)
    assert [c["tool_name"] for c in run["tool_calls"]] == ["search_knowledge_base"]
    assert live.recent_agent_runs(project, agent="other")[0]["runs"] == []


def test_paths_come_from_kirak_json(project):
    (project / "kirak.json").write_text(json.dumps({
        "database": {"name": "x"}, "log_path": "var/log", "monitoring": {"db_path": "data/m.db"}}), encoding="utf-8")
    _store(project, "data/m.db")
    _log(project, "var/log")
    assert live.recent_errors(project)[0]["source"] == "monitoring"
    assert live.request_trace(project, "r-ok")[0]["request"]["path"] == "/posts/fetch"


class TestApiDocs:
    def test_reads_the_running_app(self, project, monkeypatch):
        seen = {}

        def get(url, timeout):
            seen["url"] = url
            return httpx.Response(200, text="# App API Reference\n")

        monkeypatch.setattr(httpx, "get", get)
        data, problems = live.api_docs(project)
        assert problems == [] and data["markdown"].startswith("# App API Reference")
        assert seen["url"] == "http://localhost:8000/docs"

    def test_uses_base_url_and_docs_path(self, project, monkeypatch):
        (project / "kirak.json").write_text(json.dumps({
            "database": {"name": "x"}, "base_url": "http://127.0.0.1:9000", "docs": {"path": "/api-docs"}}),
            encoding="utf-8")
        monkeypatch.setattr(httpx, "get", lambda url, timeout: httpx.Response(200, text=url))
        assert live.api_docs(project)[0]["markdown"] == "http://127.0.0.1:9000/api-docs"

    @pytest.mark.parametrize("status,code", [(404, "docs_not_served"), (401, "docs_need_credential"),
                                             (500, "app_not_reachable")])
    def test_http_answers_become_problems(self, project, monkeypatch, status, code):
        monkeypatch.setattr(httpx, "get", lambda url, timeout: httpx.Response(status))
        assert _codes(live.api_docs(project)[1]) == [code]

    def test_app_not_running(self, project):
        data, problems = live.api_docs(project, url="http://127.0.0.1:1/docs")
        assert data is None and _codes(problems) == ["app_not_reachable"]

    def test_localhost_only_unless_allowed(self, project, monkeypatch):
        monkeypatch.setattr(httpx, "get", lambda url, timeout: httpx.Response(200, text="ok"))
        assert _codes(live.api_docs(project, url="https://api.example.com/docs")[1]) == ["host_not_allowed"]
        assert live.api_docs(project, url="https://api.example.com/docs", allow_remote=True)[0]["markdown"] == "ok"

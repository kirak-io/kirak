# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
What the project's app has been doing, read from the files it writes in development.

- The monitoring store (monitoring.db_path, SQLite in WAL mode, so reading it while the app
  writes is safe): requests, per-step timings, errors with tracebacks, captured logs, AI agent
  runs and tool calls, all tied by request_id. Written only when the monitoring module is
  enabled.
- The log file (log_path/kirak.log): every log line, when log_output includes "file".

Nothing here talks to the app: the files also answer after the app has stopped or crashed.
Only the app's GET /docs is read over HTTP, and only from localhost unless allowed.

Each function returns (data, problems) like the facts commands. Log text passes through
redact_text(), and the tool's envelope is masked again by the project's redactor.
"""

from __future__ import annotations

import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from kirak.catalog.project import read_manifest
from kirak.cli.output import Result
from kirak.core.base_module import DEFAULT_LOG_FILENAME, LOG_OUTPUT_BOTH, LOG_OUTPUT_FILE
from kirak.core.manifest import MONITORING_SINK_SQLITE, DocsManifest, KirakManifest, MonitoringManifest
from kirak.core.problems import Problem, error, warning
from kirak.core.redact import redact_text

NO_MONITORING_STORE = "no_monitoring_store"
MONITORING_STORE_UNREADABLE = "monitoring_store_unreadable"
NO_LOG_FILE = "no_log_file"
REQUEST_NOT_FOUND = "request_not_found"
HOST_NOT_ALLOWED = "host_not_allowed"
APP_NOT_REACHABLE = "app_not_reachable"
DOCS_NOT_SERVED = "docs_not_served"
DOCS_NEED_CREDENTIAL = "docs_need_credential"

MAX_LIMIT = 200
LOG_TAIL_BYTES = 2_000_000       # the newest part of kirak.log that is scanned
DOCS_TIMEOUT_SECONDS = 5.0
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
ERROR_LEVELS = ("ERROR", "CRITICAL")

# base_module.DEFAULT_LOG_FORMAT:
# "%(asctime)s - [%(request_id)s] - %(name)s - %(levelname)s - [user:%(user_id)s] - %(message)s"
_LOG_LINE = re.compile(
    r"^(?P<time>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3}) - \[(?P<request_id>[^\]]*)\] - "
    r"(?P<logger>\S+) - (?P<level>[A-Z]+) - \[user:(?P<user_id>[^\]]*)\] - (?P<message>.*)$"
)


# ---------------------------------------------------------------------------
# Locating the files
# ---------------------------------------------------------------------------

def _resolve(root: Path, path: str) -> Path:
    """Paths in kirak.json are relative to where the app runs: the project root."""
    p = Path(path)
    return p if p.is_absolute() else root / p


def _paths(root: Path, problems: List[Problem]) -> Tuple[Optional[Path], Optional[Path], Dict[str, Any]]:
    """The store path (None without the sqlite sink), the log file (None without file output) and the manifest."""
    manifest = read_manifest(root, problems)
    monitoring = manifest.get("monitoring") or {}
    sinks = monitoring.get("sinks") or MonitoringManifest().sinks
    db_path = _resolve(root, str(monitoring.get("db_path") or MonitoringManifest().db_path))
    log_dir = _resolve(root, str(manifest.get("log_path") or KirakManifest().log_path))
    log_output = manifest.get("log_output") or KirakManifest().log_output
    store = db_path if MONITORING_SINK_SQLITE in sinks else None
    log_file = log_dir / DEFAULT_LOG_FILENAME if log_output in (LOG_OUTPUT_FILE, LOG_OUTPUT_BOTH) else None
    return store, log_file, manifest


def _store(db_path: Optional[Path], problems: List[Problem], required: bool) -> Optional[sqlite3.Connection]:
    """A read-only connection to the monitoring store, or None with a problem saying why."""
    if db_path is None:
        message = ("monitoring.sinks has no \"sqlite\": records go to stdout only, so there is no "
                   "store here. Add \"sqlite\" to monitoring.sinks to query them.")
        problems.append(error(NO_MONITORING_STORE, message) if required else warning(NO_MONITORING_STORE, message))
        return None
    if not db_path.is_file():
        message = (f"No monitoring store at {db_path}: enable the monitoring module in development "
                   "(\"modules\": [..., \"monitoring\"] in kirak.local.json) to record requests and traces.")
        problems.append(error(NO_MONITORING_STORE, message) if required else warning(NO_MONITORING_STORE, message))
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("SELECT 1 FROM http_requests LIMIT 1")
        return conn
    except sqlite3.Error as exc:
        problems.append(error(MONITORING_STORE_UNREADABLE, f"Cannot read {db_path}: {exc}"))
        return None


def _limit(limit: int) -> int:
    return max(1, min(int(limit), MAX_LIMIT))


def _since(minutes: float) -> float:
    return time.time() - float(minutes) * 60


def _iso(epoch: Optional[float]) -> Optional[str]:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="milliseconds") if epoch else None


def _row(row: sqlite3.Row) -> Dict[str, Any]:
    data = dict(row)
    if "created_at" in data:
        data["created_at"] = _iso(data["created_at"])
    return data


# ---------------------------------------------------------------------------
# The log file
# ---------------------------------------------------------------------------

def _log_entries(log_file: Path) -> List[Dict[str, Any]]:
    """Entries of the newest part of kirak.log, oldest first; lines that do not start an entry
    (tracebacks) are appended to the entry before them."""
    size = log_file.stat().st_size
    with log_file.open("rb") as f:
        f.seek(max(0, size - LOG_TAIL_BYTES))
        text = f.read().decode("utf-8", errors="replace")
    entries: List[Dict[str, Any]] = []
    for line in text.splitlines():
        match = _LOG_LINE.match(line)
        if match:
            entry = match.groupdict()
            entry["request_id"] = entry["request_id"] if entry["request_id"] not in ("", "-", "None") else None
            entries.append(entry)
        elif entries:
            entries[-1]["message"] += "\n" + line
    for entry in entries:
        entry["message"] = redact_text(entry["message"])
    return entries


def _log(log_file: Optional[Path], problems: List[Problem]) -> Optional[List[Dict[str, Any]]]:
    if log_file is None:
        problems.append(error(NO_LOG_FILE, "log_output in kirak.json has no file: the app writes its log "
                                           "lines to stdout, so read them there."))
        return None
    if not log_file.is_file():
        problems.append(error(NO_LOG_FILE, f"No log file at {log_file}: the app has not run here yet, "
                                           "or log_path in kirak.json points elsewhere."))
        return None
    return _log_entries(log_file)


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

def recent_errors(root: Path, limit: int = 10, minutes: float = 60) -> Result:
    """Newest errors first: from the monitoring store (with the failing request), else the log."""
    problems: List[Problem] = []
    db_path, log_file, _ = _paths(root, problems)
    conn = _store(db_path, problems, required=False)
    if conn is not None:
        with closing(conn):
            rows = conn.execute(
                "SELECT e.created_at, e.request_id, e.exception, e.traceback, r.method, r.path, "
                "r.route, r.status_code, r.duration_ms FROM request_errors e "
                "LEFT JOIN http_requests r ON r.request_id = e.request_id "
                "WHERE e.created_at >= ? ORDER BY e.created_at DESC LIMIT ?",
                (_since(minutes), _limit(limit)),
            ).fetchall()
        return {"source": "monitoring", "errors": [_row(r) for r in rows]}, problems
    entries = _log(log_file, problems)
    if entries is None:
        return None, problems
    errors = [e for e in reversed(entries) if e["level"] in ERROR_LEVELS][: _limit(limit)]
    return {"source": "log", "errors": errors}, problems


def recent_requests(root: Path, limit: int = 20, minutes: float = 60, status: Optional[str] = None,
                    route: Optional[str] = None, slowest: bool = False) -> Result:
    """Recent requests from the monitoring store. status: "5xx", "4xx" or a code such as "404"."""
    problems: List[Problem] = []
    db_path, _, _ = _paths(root, problems)
    conn = _store(db_path, problems, required=True)
    if conn is None:
        return None, problems
    where, params = ["created_at >= ?"], [_since(minutes)]
    if status:
        if len(status) == 3 and status.endswith("xx") and status[0].isdigit():
            low = int(status[0]) * 100
            where.append("status_code >= ? AND status_code < ?")
            params += [low, low + 100]
        else:
            where.append("status_code = ?")
            params.append(int(status))
    if route:
        where.append("(route LIKE ? OR path LIKE ?)")
        params += [f"%{route}%", f"%{route}%"]
    order = "duration_ms DESC" if slowest else "created_at DESC"
    with closing(conn):
        rows = conn.execute(
            "SELECT created_at, request_id, method, path, route, status_code, duration_ms, user_id "
            f"FROM http_requests WHERE {' AND '.join(where)} ORDER BY {order} LIMIT ?",
            (*params, _limit(limit)),
        ).fetchall()
    return {"source": "monitoring", "requests": [_row(r) for r in rows]}, problems


def request_trace(root: Path, request_id: str) -> Result:
    """One request: the request, its steps, errors and captured logs; from the log file (its
    lines with that request id) when there is no monitoring store."""
    problems: List[Problem] = []
    db_path, log_file, _ = _paths(root, problems)
    conn = _store(db_path, problems, required=False)
    if conn is not None:
        with closing(conn):
            request = conn.execute("SELECT * FROM http_requests WHERE request_id = ?", (request_id,)).fetchone()
            steps = conn.execute("SELECT created_at, module, step, duration_ms, status, cache_status, "
                                 "db_duration_ms, provider_duration_ms FROM request_steps "
                                 "WHERE request_id = ? ORDER BY created_at", (request_id,)).fetchall()
            errors = conn.execute("SELECT created_at, exception, traceback FROM request_errors "
                                  "WHERE request_id = ? ORDER BY created_at", (request_id,)).fetchall()
            logs = conn.execute("SELECT created_at, logger, level, message FROM logs "
                                "WHERE request_id = ? ORDER BY created_at", (request_id,)).fetchall()
        if request is None and not (steps or errors or logs):
            problems.append(error(REQUEST_NOT_FOUND, f"No request {request_id} in the monitoring store."))
            return None, problems
        return {
            "source": "monitoring",
            "request": _row(request) if request is not None else None,
            "steps": [_row(r) for r in steps],
            "errors": [_row(r) for r in errors],
            "logs": [dict(_row(r), message=redact_text(r["message"] or "")) for r in logs],
        }, problems
    entries = _log(log_file, problems)
    if entries is None:
        return None, problems
    lines = [e for e in entries if e["request_id"] == request_id]
    if not lines:
        problems.append(error(REQUEST_NOT_FOUND, f"No log lines for request {request_id}."))
        return None, problems
    return {"source": "log", "logs": lines}, problems


def recent_agent_runs(root: Path, limit: int = 10, minutes: float = 60, agent: Optional[str] = None) -> Result:
    """Recent AI agent runs (model, tokens, cost, status) with their tool calls."""
    problems: List[Problem] = []
    db_path, _, _ = _paths(root, problems)
    conn = _store(db_path, problems, required=True)
    if conn is None:
        return None, problems
    where, params = ["created_at >= ?"], [_since(minutes)]
    if agent:
        where.append("agent_name = ?")
        params.append(agent)
    with closing(conn):
        runs = [_row(r) for r in conn.execute(
            f"SELECT * FROM ai_runs WHERE {' AND '.join(where)} ORDER BY created_at DESC LIMIT ?",
            (*params, _limit(limit)),
        ).fetchall()]
        for run in runs:
            run["tool_calls"] = [_row(r) for r in conn.execute(
                "SELECT created_at, tool_name, duration_ms, status FROM ai_tool_calls "
                "WHERE run_id = ? ORDER BY created_at", (run["run_id"],)).fetchall()]
    return {"source": "monitoring", "runs": runs}, problems


def _local(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host in LOCAL_HOSTS or host.endswith(".localhost")


def api_docs(root: Path, url: Optional[str] = None, allow_remote: bool = False) -> Result:
    """The running app's GET /docs. URL: the argument, else base_url + docs.path from kirak.json.
    Localhost only unless allow_remote."""
    import httpx

    problems: List[Problem] = []
    manifest = read_manifest(root, problems)
    if url is None:
        base = str(manifest.get("base_url") or "http://localhost:8000").rstrip("/")
        path = str((manifest.get("docs") or {}).get("path") or DocsManifest().path)
        url = base + path
    if not allow_remote and not _local(url):
        problems.append(error(HOST_NOT_ALLOWED, f"{url} is not on localhost; pass allow_remote to read it."))
        return None, problems
    try:
        response = httpx.get(url, timeout=DOCS_TIMEOUT_SECONDS)
    except httpx.HTTPError as exc:
        problems.append(error(APP_NOT_REACHABLE, f"Cannot reach {url}: {exc}. Is the app running?"))
        return None, problems
    if response.status_code == 404:
        problems.append(error(DOCS_NOT_SERVED, f"{url} returned 404: /docs is turned off (docs.enabled) "
                                               "or served at another docs.path."))
        return None, problems
    if response.status_code == 401:
        problems.append(error(DOCS_NEED_CREDENTIAL, f"{url} needs a credential (docs.public is false)."))
        return None, problems
    if response.status_code != 200:
        problems.append(error(APP_NOT_REACHABLE, f"{url} returned HTTP {response.status_code}."))
        return None, problems
    return {"url": url, "markdown": response.text}, problems

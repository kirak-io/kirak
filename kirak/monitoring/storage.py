# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
SQLite storage for kirak.monitoring -- isolated from the app's Postgres/MySQL
connection pool. See docs/Kirak Core Monitoring Architecture.md section 2.3
for the schema rationale (why four tables, why logs is separate from
request_errors, why get_trace merges in Python instead of a SQL JOIN).
"""

import asyncio
import contextlib
import json
import logging
import math
import os
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("kirak.monitoring.storage")

# Workers opening a new store at the same moment: SQLite answers "database is locked" to the
# second one's switch to WAL at once, without waiting for its busy timeout. Wait it out.
LOCKED_RETRIES = 40
LOCKED_RETRY_SECONDS = 0.25

# Rows are correlated by request_id only, not a foreign-key relationship --
# this is the full list of tables retention/size-cap operations sweep.
_TABLES = (
    "http_requests", "request_steps", "request_errors", "logs", "audit_events",
    "ai_runs", "ai_tool_calls", "mcp_calls", "integration_calls",
)
# Audit events have a retention of their own (audit_retention_days) and are the last the size cap trims.
_AUDIT_TABLE = "audit_events"
_NON_AUDIT_TABLES = tuple(t for t in _TABLES if t != _AUDIT_TABLE)

# route is the matched Starlette route template (e.g. "/{model_name}/count"),
# kept for per-route aggregation without exploding into one row per model.
# path is the concrete request path (e.g. "/users/count") for display on
# individual requests, where the unresolved template is meaningless.
_REQUEST_COLUMNS = (
    "request_id", "method", "route", "path", "status_code", "duration_ms",
    "req_bytes", "resp_bytes", "user_id", "created_at",
)
_STEP_COLUMNS = (
    "request_id", "module", "step", "duration_ms", "status", "cache_status",
    "db_duration_ms", "provider_duration_ms", "created_at",
)
_ERROR_COLUMNS = ("request_id", "exception", "traceback", "created_at")
_LOG_COLUMNS = ("request_id", "logger", "level", "message", "created_at")
# Security events from kirak.monitoring.audit.emit_audit_event (login, password change, API key).
_AUDIT_EVENT_COLUMNS = (
    "event_type", "actor_id", "actor_email", "ip_address", "user_agent", "metadata", "created_at",
)
_AI_RUN_COLUMNS = (
    "run_id", "agent_name", "model", "provider", "input_tokens", "output_tokens",
    "total_tokens", "thinking_tokens", "cached_input_tokens", "thinking_cost_usd", "cost_usd",
    "duration_ms", "turns", "tool_call_count", "status", "error_code", "conversation_id",
    "user_id", "created_at",
)
_AI_TOOL_CALL_COLUMNS = ("run_id", "tool_name", "duration_ms", "status", "error_message", "created_at")
# One row per MCP tools/call: status ok / error / asked (a confirmation form went out),
# confirmation not_needed / asked / accepted / declined / unavailable.
_MCP_CALL_COLUMNS = (
    "server", "tool", "kind", "ref", "user_id", "status", "error_code", "confirmation",
    "duration_ms", "created_at", "client_id",
)
_INTEGRATION_CALL_COLUMNS = (
    "integration", "method", "host", "path", "status", "duration_ms", "bytes", "connection_id", "created_at",
)

# When max_db_size_mb is still exceeded after time-based retention, trim the
# oldest slice of the timeline rather than picking one arbitrary row count --
# 15% sits in the documented 10-20% safety-valve range.
_SIZE_CAP_DELETE_FRACTION = 0.15

_ALERT_METRICS = ("request_rate", "5xx_count", "5xx_rate", "4xx_rate", "p95_latency", "p99_latency")

_STATUS_CLASS_RANGES = {
    "2xx": (200, 299), "3xx": (300, 399), "4xx": (400, 499), "5xx": (500, 599),
}

# Fixed latency histogram edges, in ms -- 10 edges make 11 buckets (the last
# one an unbounded "10s+" overflow). Matches the design mockup's fixed
# 25ms/200ms/2s+ scale exactly: edges[4]=200 and edges[7]=2000 are the
# fast/mid and mid/slow color-zone boundaries the frontend uses.
_LATENCY_BUCKET_EDGES_MS = (25, 50, 100, 150, 200, 500, 1000, 2000, 5000, 10000)


def _percentile(durations: List[float], pct: float) -> float:
    total = len(durations)
    return durations[_percentile_rank(total, pct)]


def _percentile_rank(total: int, pct: float) -> int:
    """0-based position, in ascending order, of the pct percentile among total values."""
    return min(math.ceil(pct * total) - 1, total - 1)


# Rows fetched per step when streaming a window; the event loop runs between steps.
_STREAM_CHUNK = 10_000

# Groups http_requests the way _resolve_route_label labels them: a CRUD route
# ("/{model_name}/fetch") splits by its concrete path, any other route is one group.
_ROUTE_GROUP_SQL = "CASE WHEN instr(route, '{model_name}') > 0 THEN path ELSE '' END"


def _pct_change(previous: float, current: float) -> Optional[float]:
    """None (not 0 or inf) when there's no meaningful baseline to compare
    against -- lets callers hide the trend badge instead of showing a
    nonsensical +inf% or a change-from-nothing 0%."""
    if not previous:
        return None
    return (current - previous) / previous * 100


def _route_matches(resolved_label: str, routes: List[str]) -> bool:
    """True if resolved_label (e.g. "/posts/fetch", already through
    _resolve_route_label) falls under one of an alert rule's configured
    routes -- either a bare model name ("posts", matching that model's
    whole CRUD group) or a literal custom route ("/webhook/stripe"), per
    docs/Kirak Monitoring Alerts Design.md section 6.11. Matched as a
    contiguous segment subsequence, not a prefix, so an optional
    kirak_prefix ahead of the match doesn't break it."""
    segments = [s for s in resolved_label.split("/") if s]
    for entry in routes:
        target = [s for s in entry.split("/") if s]
        if not target:
            continue
        span = len(target)
        if any(segments[i:i + span] == target for i in range(len(segments) - span + 1)):
            return True
    return False


def _resolve_route_label(route: str, path: str) -> str:
    """Substitutes the concrete model name into a "/{model_name}/op"
    template so route breakdown reads "users/fetch" instead of the raw
    placeholder -- CRUD routes have exactly one dynamic segment
    ({model_name}, see crud_router.py), so a straight index swap is safe.
    Non-CRUD routes (no {model_name}) pass through unchanged."""
    if "{model_name}" not in route or not path:
        return route
    route_parts = route.split("/")
    path_parts = path.split("/")
    if len(route_parts) != len(path_parts):
        return route
    idx = route_parts.index("{model_name}")
    route_parts[idx] = path_parts[idx]
    return "/".join(route_parts)

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS http_requests (
        id INTEGER PRIMARY KEY,
        request_id TEXT,
        method TEXT,
        route TEXT,
        path TEXT,
        status_code INTEGER,
        duration_ms REAL,
        req_bytes INTEGER,
        resp_bytes INTEGER,
        user_id TEXT,
        created_at REAL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_http_requests_created_at ON http_requests(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_http_requests_request_id ON http_requests(request_id)",
    """
    CREATE TABLE IF NOT EXISTS request_steps (
        id INTEGER PRIMARY KEY,
        request_id TEXT,
        module TEXT,
        step TEXT,
        duration_ms REAL,
        status TEXT,
        cache_status TEXT,
        db_duration_ms REAL,
        provider_duration_ms REAL,
        created_at REAL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_request_steps_request_id ON request_steps(request_id)",
    "CREATE INDEX IF NOT EXISTS idx_request_steps_created_at ON request_steps(created_at)",
    """
    CREATE TABLE IF NOT EXISTS request_errors (
        id INTEGER PRIMARY KEY,
        request_id TEXT,
        exception TEXT,
        traceback TEXT,
        created_at REAL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_request_errors_request_id ON request_errors(request_id)",
    """
    CREATE TABLE IF NOT EXISTS logs (
        id INTEGER PRIMARY KEY,
        request_id TEXT,
        logger TEXT,
        level TEXT,
        message TEXT,
        created_at REAL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_logs_request_id ON logs(request_id)",
    "CREATE INDEX IF NOT EXISTS idx_logs_created_at ON logs(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_logs_level ON logs(level)",
    """
    CREATE TABLE IF NOT EXISTS audit_events (
        id INTEGER PRIMARY KEY,
        event_type TEXT,
        actor_id TEXT,
        actor_email TEXT,
        ip_address TEXT,
        user_agent TEXT,
        metadata TEXT,
        created_at REAL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_audit_events_created_at ON audit_events(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_audit_events_event_type ON audit_events(event_type, created_at)",
    """
    CREATE TABLE IF NOT EXISTS ai_runs (
        id INTEGER PRIMARY KEY,
        run_id TEXT,
        agent_name TEXT,
        model TEXT,
        provider TEXT,
        input_tokens INTEGER,
        output_tokens INTEGER,
        total_tokens INTEGER,
        thinking_tokens INTEGER,
        cached_input_tokens INTEGER,
        thinking_cost_usd REAL,
        cost_usd REAL,
        duration_ms REAL,
        turns INTEGER,
        tool_call_count INTEGER,
        status TEXT,
        error_code TEXT,
        conversation_id TEXT,
        user_id TEXT,
        created_at REAL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ai_runs_created_at ON ai_runs(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_ai_runs_agent_name ON ai_runs(agent_name, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_ai_runs_model ON ai_runs(model, created_at)",
    """
    CREATE TABLE IF NOT EXISTS ai_tool_calls (
        id INTEGER PRIMARY KEY,
        run_id TEXT,
        tool_name TEXT,
        duration_ms REAL,
        status TEXT,
        error_message TEXT,
        created_at REAL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ai_tool_calls_run_id ON ai_tool_calls(run_id)",
    "CREATE INDEX IF NOT EXISTS idx_ai_tool_calls_tool_name ON ai_tool_calls(tool_name, created_at)",
    """
    CREATE TABLE IF NOT EXISTS mcp_calls (
        id INTEGER PRIMARY KEY,
        server TEXT,
        tool TEXT,
        kind TEXT,
        ref TEXT,
        user_id TEXT,
        status TEXT,
        error_code TEXT,
        confirmation TEXT,
        duration_ms REAL,
        created_at REAL,
        client_id TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_mcp_calls_created_at ON mcp_calls(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_mcp_calls_server_tool ON mcp_calls(server, tool, created_at)",
    """
    CREATE TABLE IF NOT EXISTS integration_calls (
        id INTEGER PRIMARY KEY,
        integration TEXT,
        method TEXT,
        host TEXT,
        path TEXT,
        status INTEGER,
        duration_ms REAL,
        bytes INTEGER,
        connection_id TEXT,
        created_at REAL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_integration_calls_created_at ON integration_calls(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_integration_calls_integration ON integration_calls(integration, created_at)",
)


class MonitoringStorage:
    """Owns the aiosqlite connection and all schema/query logic for one metrics.db file."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._conn: Optional[Any] = None
        # (st_dev, st_ino) of the file opened by connect(): a deleted or swapped
        # file at db_path no longer matches it.
        self._identity: Optional[tuple] = None

    async def connect(self) -> None:
        try:
            import aiosqlite
        except ImportError as e:
            raise ImportError(
                "Monitoring module requires aiosqlite. Install with: pip install kirak[monitoring]"
            ) from e

        dirname = os.path.dirname(self.db_path)
        if dirname:
            os.makedirs(dirname, exist_ok=True)

        try:
            await self._open_waiting_for_lock(aiosqlite)
        except sqlite3.DatabaseError as exc:
            # OperationalError (permissions, a directory at db_path, locked) is a
            # setup problem and must still fail startup. Anything else means the
            # file itself is damaged: keep it for inspection and start empty, so
            # an optional metrics store cannot take the API down. Close first:
            # a half-open connection keeps its worker thread (and, on Windows,
            # the file) alive.
            await self.close()
            if isinstance(exc, sqlite3.OperationalError):
                raise
            moved_to = self._move_store_aside()
            logger.error(
                "Monitoring store %s is not a valid SQLite database (%s); moved it to %s "
                "and started an empty store",
                self.db_path, exc, moved_to,
            )
            await self._open(aiosqlite)

    async def _open_waiting_for_lock(self, aiosqlite: Any) -> None:
        for attempt in range(LOCKED_RETRIES):
            try:
                await self._open(aiosqlite)
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) or attempt == LOCKED_RETRIES - 1:
                    raise
                await self.close()
                await asyncio.sleep(LOCKED_RETRY_SECONDS)

    async def _open(self, aiosqlite: Any) -> None:
        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode = WAL")
        await self._conn.execute("PRAGMA synchronous = NORMAL")
        await self._conn.execute("PRAGMA temp_store = MEMORY")
        for statement in _SCHEMA_STATEMENTS:
            await self._conn.execute(statement)
        await self._add_path_column_if_missing()
        await self._add_cache_status_column_if_missing()
        await self._add_timing_columns_if_missing()
        await self._add_tool_error_column_if_missing()
        await self._add_ai_run_token_columns_if_missing()
        await self._add_mcp_client_column_if_missing()
        await self._conn.commit()
        self._identity = self._file_identity()

    def _file_identity(self) -> Optional[tuple]:
        try:
            stat = os.stat(self.db_path)
        except FileNotFoundError:
            return None
        return (stat.st_dev, stat.st_ino)

    def is_current(self) -> bool:
        """False when the file at db_path is no longer the one this connection has
        open (deleted or replaced): writes would go to a file nobody can read."""
        identity = self._file_identity()
        return identity is not None and identity == self._identity

    async def reopen_if_replaced(self) -> bool:
        """Reopen the store when the file at db_path was deleted or replaced while
        open. Otherwise SQLite keeps writing to the unlinked file, and everything
        until restart is lost. Returns True when it reopened. Call it only from the
        writer (the flush loop): it closes the connection."""
        if self._conn is None or self.is_current():
            return False
        logger.error(
            "Monitoring store %s was deleted or replaced while running; reopening it "
            "(records written since the change, up to one batch interval, are lost)",
            self.db_path,
        )
        await self.close()
        await self.connect()
        return True

    def _move_store_aside(self) -> str:
        """Rename the store and its -wal / -shm to <name>.corrupt-<UTC timestamp>.
        Returns the new name of the main file."""
        suffix = time.strftime(".corrupt-%Y%m%d-%H%M%S", time.gmtime())
        for path in (self.db_path, f"{self.db_path}-wal", f"{self.db_path}-shm"):
            if os.path.exists(path):
                os.replace(path, path + suffix)
        return self.db_path + suffix

    async def _add_path_column_if_missing(self) -> None:
        """CREATE TABLE IF NOT EXISTS doesn't add columns to a table that
        already exists -- an already-deployed metrics.db predating the path
        column needs this migrated in explicitly."""
        async with self._conn.execute("PRAGMA table_info(http_requests)") as cursor:
            columns = await cursor.fetchall()
        if not any(col["name"] == "path" for col in columns):
            await self._conn.execute("ALTER TABLE http_requests ADD COLUMN path TEXT")

    async def _add_cache_status_column_if_missing(self) -> None:
        """Same reasoning as _add_path_column_if_missing: an already-deployed
        metrics.db predating query caching needs this migrated in explicitly."""
        async with self._conn.execute("PRAGMA table_info(request_steps)") as cursor:
            columns = await cursor.fetchall()
        if not any(col["name"] == "cache_status" for col in columns):
            await self._conn.execute("ALTER TABLE request_steps ADD COLUMN cache_status TEXT")

    async def _add_timing_columns_if_missing(self) -> None:
        """Same reasoning as _add_path_column_if_missing: an already-deployed
        metrics.db predating DB/provider sub-step timing needs these migrated
        in explicitly."""
        async with self._conn.execute("PRAGMA table_info(request_steps)") as cursor:
            columns = await cursor.fetchall()
        existing = {col["name"] for col in columns}
        if "db_duration_ms" not in existing:
            await self._conn.execute("ALTER TABLE request_steps ADD COLUMN db_duration_ms REAL")
        if "provider_duration_ms" not in existing:
            await self._conn.execute("ALTER TABLE request_steps ADD COLUMN provider_duration_ms REAL")

    async def _add_tool_error_column_if_missing(self) -> None:
        """Same reasoning as _add_path_column_if_missing: an already-deployed
        metrics.db predating ai_tool_calls.error_message needs it migrated in."""
        async with self._conn.execute("PRAGMA table_info(ai_tool_calls)") as cursor:
            columns = await cursor.fetchall()
        if not any(col["name"] == "error_message" for col in columns):
            await self._conn.execute("ALTER TABLE ai_tool_calls ADD COLUMN error_message TEXT")

    async def _add_mcp_client_column_if_missing(self) -> None:
        """Same reasoning as _add_path_column_if_missing: an already-deployed
        metrics.db predating mcp_calls.client_id needs it migrated in."""
        async with self._conn.execute("PRAGMA table_info(mcp_calls)") as cursor:
            columns = await cursor.fetchall()
        if not any(col["name"] == "client_id" for col in columns):
            await self._conn.execute("ALTER TABLE mcp_calls ADD COLUMN client_id TEXT")

    async def _add_ai_run_token_columns_if_missing(self) -> None:
        """Same reasoning as _add_path_column_if_missing: an already-deployed metrics.db
        predating the ai_runs thinking and cached-input columns needs them migrated in."""
        async with self._conn.execute("PRAGMA table_info(ai_runs)") as cursor:
            columns = await cursor.fetchall()
        existing = {col["name"] for col in columns}
        for name, sql_type in (("thinking_tokens", "INTEGER"), ("cached_input_tokens", "INTEGER"),
                               ("thinking_cost_usd", "REAL")):
            if name not in existing:
                await self._conn.execute(f"ALTER TABLE ai_runs ADD COLUMN {name} {sql_type}")

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    # ------------------------------------------------------------------ #
    # Batch insert -- one executemany() per table per flush cycle
    # ------------------------------------------------------------------ #

    async def insert_requests(self, records: List[Dict[str, Any]]) -> None:
        await self._insert_many("http_requests", _REQUEST_COLUMNS, records)

    async def insert_steps(self, records: List[Dict[str, Any]]) -> None:
        await self._insert_many("request_steps", _STEP_COLUMNS, records)

    async def insert_errors(self, records: List[Dict[str, Any]]) -> None:
        await self._insert_many("request_errors", _ERROR_COLUMNS, records)

    async def insert_logs(self, records: List[Dict[str, Any]]) -> None:
        await self._insert_many("logs", _LOG_COLUMNS, records)

    async def insert_audit_events(self, records: List[Dict[str, Any]]) -> None:
        await self._insert_many("audit_events", _AUDIT_EVENT_COLUMNS, records)

    async def insert_ai_runs(self, records: List[Dict[str, Any]]) -> None:
        # The thinking and cached-input columns are newer than the others: a record without
        # them (an older producer) must not fail the whole batch.
        records = [{"thinking_tokens": None, "cached_input_tokens": None, "thinking_cost_usd": None, **record}
                   for record in records]
        await self._insert_many("ai_runs", _AI_RUN_COLUMNS, records)

    async def insert_ai_tool_calls(self, records: List[Dict[str, Any]]) -> None:
        # error_message is newer than the other columns: a record without it (a completed call,
        # or an older producer) must not fail the whole batch.
        records = [{"error_message": None, **record} for record in records]
        await self._insert_many("ai_tool_calls", _AI_TOOL_CALL_COLUMNS, records)

    async def insert_mcp_calls(self, records: List[Dict[str, Any]]) -> None:
        await self._insert_many("mcp_calls", _MCP_CALL_COLUMNS, records)

    async def insert_integration_calls(self, records: List[Dict[str, Any]]) -> None:
        await self._insert_many("integration_calls", _INTEGRATION_CALL_COLUMNS, records)

    async def _insert_many(
        self, table: str, columns: tuple, records: List[Dict[str, Any]]
    ) -> None:
        if not records:
            return
        placeholders = ", ".join("?" for _ in columns)
        column_list = ", ".join(columns)
        sql = f"INSERT INTO {table} ({column_list}) VALUES ({placeholders})"
        values = [tuple(record[c] for c in columns) for record in records]
        await self._conn.executemany(sql, values)
        await self._conn.commit()

    # ------------------------------------------------------------------ #
    # Retention
    # ------------------------------------------------------------------ #

    async def delete_older_than(self, cutoff_ts: float, audit_cutoff_ts: Optional[float] = None) -> None:
        """Deletes rows created before cutoff_ts; audit events before audit_cutoff_ts when given."""
        await self._delete_older_than(_NON_AUDIT_TABLES, cutoff_ts)
        await self._delete_older_than((_AUDIT_TABLE,), cutoff_ts if audit_cutoff_ts is None else audit_cutoff_ts)

    async def _delete_older_than(self, tables: Tuple[str, ...], cutoff_ts: float) -> None:
        for table in tables:
            await self._conn.execute(f"DELETE FROM {table} WHERE created_at < ?", (cutoff_ts,))
        await self._conn.commit()

    async def enforce_size_cap(self, max_db_size_mb: int) -> None:
        """Safety valve if time-based retention alone isn't enough. Over
        max_db_size_mb on disk: first reclaim free pages (deleted rows do not
        shrink the file); if still over, drop the oldest 15% of rows across
        the tables other than audit_events (by created_at) and reclaim again;
        if still over, the oldest 15% of the audit events too."""
        cap_bytes = max_db_size_mb * 1024 * 1024
        if self.file_size_bytes() <= cap_bytes:
            return

        await self._reclaim_space()
        for tables in (_NON_AUDIT_TABLES, (_AUDIT_TABLE,)):
            if self.file_size_bytes() <= cap_bytes:
                return
            await self._trim_oldest(tables, max_db_size_mb)

    async def _trim_oldest(self, tables: Tuple[str, ...], max_db_size_mb: int) -> None:
        cutoff_ts = await self._size_cap_cutoff(tables)
        if cutoff_ts is None:
            return

        size_mb = self.file_size_bytes() / (1024 * 1024)
        await self._delete_older_than(tables, cutoff_ts)
        await self._reclaim_space()
        logger.warning(
            "metrics.db was %.1fMB (over max_db_size_mb=%d) after time-based retention; "
            "deleted the oldest %d%% of rows (created_at < %.0f) in %s; now %.1fMB",
            size_mb, max_db_size_mb, int(_SIZE_CAP_DELETE_FRACTION * 100), cutoff_ts,
            ", ".join(tables), self.file_size_bytes() / (1024 * 1024),
        )

    async def _size_cap_cutoff(self, tables: Tuple[str, ...]) -> Optional[float]:
        """created_at below which the oldest _SIZE_CAP_DELETE_FRACTION of the rows
        of these tables (all of them together, not each) lie. None when there is
        too little to trim."""
        count_row = await self._fetch_one(
            "SELECT " + " + ".join(f"(SELECT COUNT(*) FROM {t})" for t in tables) + " AS n"
        )
        offset = int(count_row["n"] * _SIZE_CAP_DELETE_FRACTION)
        if offset == 0:
            return None
        timeline = " UNION ALL ".join(f"SELECT created_at FROM {t}" for t in tables)
        cutoff_row = await self._fetch_one(
            f"SELECT created_at FROM ({timeline}) ORDER BY created_at LIMIT 1 OFFSET ?",
            (offset,),
        )
        return cutoff_row["created_at"] if cutoff_row else None

    async def _reclaim_space(self) -> None:
        """Give free pages back to the filesystem: move the WAL into the main
        file, rebuild it without free pages, and empty the WAL again. Each
        statement is read to the end: an unfinished one (wal_checkpoint
        returns a row) makes VACUUM fail with "SQL statements in progress"."""
        for sql in ("PRAGMA wal_checkpoint(TRUNCATE)", "VACUUM", "PRAGMA wal_checkpoint(TRUNCATE)"):
            async with self._conn.execute(sql) as cursor:
                await cursor.fetchall()

    def file_size_bytes(self) -> int:
        """Bytes on disk: the store plus its -wal and -shm. Recent writes live in
        the WAL until a checkpoint, so the main file alone undercounts."""
        total = 0
        for path in (self.db_path, f"{self.db_path}-wal", f"{self.db_path}-shm"):
            try:
                total += os.path.getsize(path)
            except OSError:
                continue
        return total

    async def ping(self) -> bool:
        """Lightweight reachability check for /monitoring/health."""
        try:
            await self._conn.execute("SELECT 1")
            return True
        except Exception:
            return False

    # ------------------------------------------------------------------ #
    # Aggregate / trace queries
    # ------------------------------------------------------------------ #

    # Window aggregates over http_requests. A busy app has millions of rows
    # in a window; turning them into dicts and sorting them on the event loop froze
    # every other request for seconds. Here SQLite does the scanning and sorting on
    # aiosqlite's thread (it releases the GIL), and Python only walks sorted rows in
    # chunks, so the event loop runs between chunks. SQL window functions were
    # tried and were several times slower than a plain ORDER BY on SQLite.

    async def _stream(self, sql: str, params: tuple):
        """The query's rows, _STREAM_CHUNK at a time. Use under contextlib.aclosing
        when breaking out early, so the cursor is closed at once."""
        async with self._conn.execute(sql, params) as cursor:
            while True:
                rows = await cursor.fetchmany(_STREAM_CHUNK)
                if not rows:
                    return
                yield rows

    async def _http_totals(self, where: str, params: tuple) -> Optional[Dict[str, Any]]:
        """n, e5 (5xx), e4 (4xx), dsum and last (newest created_at) of the matching
        http_requests rows; None when there are none."""
        row = await self._fetch_one(
            "SELECT COUNT(*) AS n, SUM(status_code >= 500) AS e5, "
            "SUM(status_code BETWEEN 400 AND 499) AS e4, SUM(duration_ms) AS dsum, "
            f"MAX(created_at) AS last FROM http_requests WHERE {where}",
            params,
        )
        return row if row and row["n"] else None

    async def _http_percentiles(
        self, where: str, params: tuple, total: int, pcts: Tuple[float, ...],
    ) -> Dict[float, float]:
        """pct -> the duration _percentile() picks among the `total` matching rows."""
        wanted: Dict[int, List[float]] = {}
        for pct in pcts:
            wanted.setdefault(_percentile_rank(total, pct), []).append(pct)
        found: Dict[float, float] = {}
        seen = 0
        sql = f"SELECT duration_ms FROM http_requests WHERE {where} ORDER BY duration_ms"
        async with contextlib.aclosing(self._stream(sql, params)) as chunks:
            async for rows in chunks:
                for rank, rank_pcts in wanted.items():
                    if seen <= rank < seen + len(rows):
                        for pct in rank_pcts:
                            found[pct] = rows[rank - seen][0]
                seen += len(rows)
                if len(found) == len(pcts):
                    break
        return found

    @staticmethod
    def _route_group_condition(groups: List[tuple]) -> Tuple[str, tuple]:
        """SQL selecting the rows of the given (route, route group) pairs; group '' is
        a whole route. IN lists, not an OR per pair: SQLite caps expression depth."""
        whole = sorted({route for route, group in groups if not group})
        pairs = sorted({(route, group) for route, group in groups if group})
        parts, params = [], []
        if whole:
            parts.append(f"route IN ({', '.join('?' for _ in whole)})")
            params += whole
        if pairs:
            parts.append(f"(route, path) IN (VALUES {', '.join('(?, ?)' for _ in pairs)})")
            params += [value for pair in pairs for value in pair]
        return f"({' OR '.join(parts) or '0'})", tuple(params)

    async def _window_stats(self, lo: float, hi: float, hi_inclusive: bool = False) -> Dict[str, Any]:
        """Aggregate stats over an arbitrary [lo, hi) (or [lo, hi] when
        hi_inclusive) range -- shared by get_summary()'s current and prior
        window (for trend deltas). The current window needs hi_inclusive:
        it's bounded by "now", sampled from time.time() right before this
        query -- on a clock whose resolution is coarser than the gap
        between a request's insert and this read, "now" can equal a
        just-inserted row's created_at exactly, and a strict "<" would drop
        it from its own current window."""
        op = "<=" if hi_inclusive else "<"
        where, params = f"created_at >= ? AND created_at {op} ?", (lo, hi)
        window = await self._http_totals(where, params)
        if window is None:
            return {
                "request_count": 0, "rps": 0.0, "error_rate": 0.0, "error_count": 0,
                "p50_duration_ms": 0.0, "p95_duration_ms": 0.0, "p99_duration_ms": 0.0,
            }

        total = window["n"]
        pct = await self._http_percentiles(where, params, total, (0.50, 0.95, 0.99))
        return {
            "request_count": total,
            "rps": total / (hi - lo),
            "error_rate": window["e5"] / total,
            "error_count": window["e5"],
            "p50_duration_ms": pct[0.50],
            "p95_duration_ms": pct[0.95],
            "p99_duration_ms": pct[0.99],
        }

    async def get_summary(self, window_seconds: int, now: Optional[float] = None) -> Dict[str, Any]:
        """Current-window RED stats plus trend deltas against the
        immediately preceding window of equal length -- feeds Overview's
        KPI cards, including the mockup's up/down change indicators.
        *_change_pct/_pp are None (not 0 or inf) when the prior window has
        no traffic to compare against."""
        import time as _time

        now_ts = now if now is not None else _time.time()
        current = await self._window_stats(now_ts - window_seconds, now_ts, hi_inclusive=True)
        previous = await self._window_stats(now_ts - 2 * window_seconds, now_ts - window_seconds)

        error_rate_change_pp = (
            None if previous["request_count"] == 0 or current["request_count"] == 0
            else current["error_rate"] - previous["error_rate"]
        )

        return {
            "window_seconds": window_seconds,
            "request_count": current["request_count"],
            "rps": current["rps"],
            "rps_change_pct": _pct_change(previous["rps"], current["rps"]),
            "error_rate": current["error_rate"],
            "error_count": current["error_count"],
            "error_rate_change_pp": error_rate_change_pp,
            "p50_duration_ms": current["p50_duration_ms"],
            "p95_duration_ms": current["p95_duration_ms"],
            "p99_duration_ms": current["p99_duration_ms"],
            "p95_change_pct": _pct_change(previous["p95_duration_ms"], current["p95_duration_ms"]),
        }

    async def get_route_breakdown(self, window_seconds: int, now: Optional[float] = None) -> Dict[str, Any]:
        """Per-(resolved route, method) aggregate over the window --
        request_count, error_count, avg/p95/p99 duration_ms, last_seen.
        CRUD routes are templated ("/{model_name}/fetch") so every model
        shares one Starlette route; _resolve_route_label swaps in the
        concrete model name per row so the breakdown reads "users/fetch"
        instead of the raw placeholder, splitting what was one shared row
        into one row per (model, operation). SQLite sorts the window by route
        group and duration; the groups are tallied here as the sorted rows
        stream by (see _stream). Sorted by last_seen descending (most
        recently active route first) rather than request_count, so a route
        that just started erroring surfaces immediately instead of sitting
        below high-traffic routes that happened to fire earlier."""
        import time as _time

        cutoff = (now if now is not None else _time.time()) - window_seconds
        sql = (
            f"SELECT method, route, {_ROUTE_GROUP_SQL}, duration_ms, status_code, created_at "
            f"FROM http_requests WHERE created_at >= ? ORDER BY method, route, {_ROUTE_GROUP_SQL}, duration_ms"
        )
        # (label, method) -> [durations, error_count, last_seen, route groups]
        labels: Dict[tuple, list] = {}
        current_group = None
        tally: list = []
        async for rows in self._stream(sql, (cutoff,)):
            for method, route, group, duration, status_code, created_at in rows:
                if (method, route, group) != current_group:
                    current_group = (method, route, group)
                    key = (_resolve_route_label(route, group), method)
                    tally = labels.setdefault(key, [[], 0, created_at, 0])
                    tally[3] += 1
                tally[0].append(duration)
                if status_code >= 500:
                    tally[1] += 1
                if created_at > tally[2]:
                    tally[2] = created_at

        routes = []
        for (label, method), (durations, error_count, last_seen, group_count) in labels.items():
            if group_count > 1:
                # Route groups resolving to one label (a literal route equal to a resolved
                # CRUD one): each arrived sorted, their concatenation is not.
                durations.sort()
            total = len(durations)
            routes.append({
                "route": label,
                "method": method,
                "request_count": total,
                "error_count": error_count,
                "avg_duration_ms": sum(durations) / total,
                "p95_duration_ms": _percentile(durations, 0.95),
                "p99_duration_ms": _percentile(durations, 0.99),
                "last_seen": last_seen,
            })
        routes.sort(key=lambda r: r["last_seen"], reverse=True)

        return {"window_seconds": window_seconds, "routes": routes}

    async def get_timeseries(
        self,
        window_seconds: int,
        bucket_seconds: Optional[int] = None,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Per-time-bucket request_count, avg_duration_ms, and error stats over
        the window -- feeds Overview's Traffic & Latency chart and the KPI
        row's mini-sparklines. bucket_seconds defaults to window_seconds/30
        (~30 points, matching the mini-sparkline target density). Buckets are
        aligned to now and always fully populated (zero-filled) so gaps with
        no traffic render as zero, not as a missing point."""
        import time as _time

        now_ts = now if now is not None else _time.time()
        if bucket_seconds is None:
            bucket_seconds = max(1, window_seconds // 30)

        cutoff = now_ts - window_seconds
        bucket_count = math.ceil(window_seconds / bucket_seconds)
        # created_at ranges [cutoff, now_ts]; clip the top edge into the last
        # bucket instead of dropping a request that landed exactly on now_ts
        # (e.g. window_seconds an exact multiple of bucket_seconds puts it one
        # past the last index otherwise). Counted in SQL, not on the event loop.
        rows = await self._fetch_all(
            "SELECT MIN(MAX(CAST((created_at - ?) / ? AS INTEGER), 0), ?) AS i, COUNT(*) AS n, "
            "SUM(duration_ms) AS dsum, SUM(status_code >= 500) AS e5 "
            "FROM http_requests WHERE created_at >= ? GROUP BY i",
            (cutoff, bucket_seconds, bucket_count - 1, cutoff),
        )
        by_index = {row["i"]: row for row in rows}

        buckets = []
        for i in range(bucket_count):
            row = by_index.get(i)
            request_count = row["n"] if row else 0
            errors = row["e5"] if row else 0
            buckets.append({
                "bucket_start": now_ts - window_seconds + i * bucket_seconds,
                "request_count": request_count,
                "avg_duration_ms": (row["dsum"] / request_count) if request_count else 0.0,
                "error_count": errors,
                "error_rate": (errors / request_count) if request_count else 0.0,
            })

        return {"window_seconds": window_seconds, "bucket_seconds": bucket_seconds, "buckets": buckets}

    async def get_latency_histogram(self, window_seconds: int, now: Optional[float] = None) -> Dict[str, Any]:
        """Bucketed duration_ms distribution across all routes in the window --
        feeds API Performance's Latency Distribution chart. Fixed bucket edges
        (not percentile-based) so the chart's shape is comparable across
        windows and deploys, matching the mockup's fixed 25ms/200ms/2s+
        scale (5 fast buckets up to 200ms, 3 mid buckets up to 2s, 3 slow
        buckets beyond that)."""
        import time as _time

        cutoff = (now if now is not None else _time.time()) - window_seconds
        # Bucket i holds durations with exactly i edges <= them (bisect_right).
        bucket_sql = " ".join(
            f"WHEN duration_ms < {edge!r} THEN {i}" for i, edge in enumerate(_LATENCY_BUCKET_EDGES_MS)
        )
        rows = await self._fetch_all(
            f"SELECT CASE {bucket_sql} ELSE {len(_LATENCY_BUCKET_EDGES_MS)} END AS i, COUNT(*) AS n "
            "FROM http_requests WHERE created_at >= ? GROUP BY i",
            (cutoff,),
        )

        counts = [0] * (len(_LATENCY_BUCKET_EDGES_MS) + 1)
        for row in rows:
            counts[row["i"]] = row["n"]

        buckets = []
        lower = 0
        for edge, count in zip(_LATENCY_BUCKET_EDGES_MS, counts):
            buckets.append({"min_ms": lower, "max_ms": edge, "count": count})
            lower = edge
        buckets.append({"min_ms": lower, "max_ms": None, "count": counts[-1]})

        return {"window_seconds": window_seconds, "total_count": sum(counts), "buckets": buckets}

    async def get_recent_requests(
        self,
        window_seconds: int,
        limit: int = 20,
        status_class: Optional[str] = None,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Most recent individual requests in the window, newest first --
        feeds the Recent Errors/Requests list (Overview, API Performance) so
        activity is discoverable without already knowing a request_id.
        status_class narrows to one HTTP status family ("2xx".."5xx");
        None returns every status."""
        import time as _time

        cutoff = (now if now is not None else _time.time()) - window_seconds
        query = (
            "SELECT request_id, method, route, path, status_code, duration_ms, created_at "
            "FROM http_requests WHERE created_at >= ?"
        )
        params: List[Any] = [cutoff]
        if status_class is not None:
            lo, hi = _STATUS_CLASS_RANGES[status_class]
            query += " AND status_code BETWEEN ? AND ?"
            params += [lo, hi]
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)

        rows = await self._fetch_all(query, tuple(params))
        return {"window_seconds": window_seconds, "requests": rows}

    async def evaluate_metric(
        self,
        metric: str,
        window_seconds: int,
        routes: Optional[List[str]] = None,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Ad-hoc RED aggregate for one alert-rule check (docs/Kirak
        Monitoring Alerts Design.md section 3.1) -- shares get_summary()'s
        window-query shape but is metric-scoped and optionally
        route-filtered instead of returning every RED stat at once.
        `health` never reaches this (liveness only, no query, handled by
        the router). Zero-sample windows return 0.0 for rate/count metrics
        (no traffic is a well-defined, comparable reading -- e.g. a
        request_rate < threshold rule should fire on true silence) but
        None for percentile metrics (nothing to compute a percentile
        over)."""
        import time as _time

        now_ts = now if now is not None else _time.time()
        if metric not in _ALERT_METRICS:
            raise ValueError(f"unsupported metric: {metric}")
        where, params = "created_at >= ? AND created_at <= ?", (now_ts - window_seconds, now_ts)
        if routes:
            # Route labels are matched in Python per distinct route group (a handful),
            # not per row; the rows are then selected in SQL.
            groups = await self._fetch_all(
                f"SELECT DISTINCT route, {_ROUTE_GROUP_SQL} AS route_group FROM http_requests WHERE {where}",
                params,
            )
            matched = [
                (g["route"], g["route_group"]) for g in groups
                if _route_matches(_resolve_route_label(g["route"], g["route_group"]), routes)
            ]
            condition, condition_params = self._route_group_condition(matched)
            where, params = f"{where} AND {condition}", params + condition_params

        pct = {"p95_latency": 0.95, "p99_latency": 0.99}.get(metric)
        window = await self._http_totals(where, params)
        sample_count = window["n"] if window else 0

        if metric == "request_rate":
            return {"value": sample_count / window_seconds, "sample_count": sample_count}
        if pct is not None:
            if not window:
                return {"value": None, "sample_count": 0}
            found = await self._http_percentiles(where, params, sample_count, (pct,))
            return {"value": found[pct], "sample_count": sample_count}
        if not window:
            return {"value": 0.0, "sample_count": 0}
        if metric == "5xx_count":
            return {"value": float(window["e5"]), "sample_count": sample_count}
        errors = window["e5"] if metric == "5xx_rate" else window["e4"]
        return {"value": errors / sample_count, "sample_count": sample_count}

    async def get_trace(self, request_id: str) -> Dict[str, Any]:
        request_row = await self._fetch_one(
            "SELECT request_id, method, route, path, status_code, duration_ms, req_bytes, "
            "resp_bytes, user_id, created_at FROM http_requests WHERE request_id = ?",
            (request_id,),
        )
        steps = await self._fetch_all(
            "SELECT module, step, duration_ms, status, cache_status, db_duration_ms, "
            "provider_duration_ms, created_at FROM request_steps "
            "WHERE request_id = ? ORDER BY created_at",
            (request_id,),
        )
        errors = await self._fetch_all(
            "SELECT exception, traceback, created_at FROM request_errors "
            "WHERE request_id = ? ORDER BY created_at",
            (request_id,),
        )
        logs = await self._fetch_all(
            "SELECT logger, level, message, created_at FROM logs "
            "WHERE request_id = ? ORDER BY created_at",
            (request_id,),
        )
        return {"request": request_row, "steps": steps, "errors": errors, "logs": logs}

    # ------------------------------------------------------------------ #
    # AI usage queries -- same fetch-then-aggregate-in-Python style as the
    # HTTP queries above (no SQL GROUP BY, per-group percentiles need each
    # group's own sorted durations anyway). No app_id anywhere, matching
    # http_requests.
    # ------------------------------------------------------------------ #

    async def get_ai_summary(self, window_seconds: int, now: Optional[float] = None) -> Dict[str, Any]:
        """Overall AI usage KPIs for the window. Empty-window convention
        matches get_summary(): 0/0.0 for counts and rates, None for
        percentiles/averages -- nothing to average over zero runs."""
        import time as _time

        now_ts = now if now is not None else _time.time()
        cutoff = now_ts - window_seconds
        rows = await self._fetch_all(
            "SELECT status, cost_usd, input_tokens, output_tokens, total_tokens, thinking_tokens, "
            "cached_input_tokens, thinking_cost_usd, duration_ms FROM ai_runs "
            "WHERE created_at >= ? AND created_at <= ?",
            (cutoff, now_ts),
        )

        run_count = len(rows)
        if run_count == 0:
            return {
                "window_seconds": window_seconds, "run_count": 0, "completed_count": 0,
                "failed_count": 0, "error_rate": 0.0, "total_cost_usd": 0.0,
                "total_input_tokens": 0, "total_output_tokens": 0, "total_tokens": 0,
                "total_thinking_tokens": 0, "total_cached_input_tokens": 0, "total_thinking_cost_usd": 0.0,
                "avg_cost_usd": None, "avg_duration_ms": None, "p95_duration_ms": None,
            }

        completed_count = sum(1 for r in rows if r["status"] == "completed")
        failed_count = sum(1 for r in rows if r["status"] == "failed")
        total_cost_usd = sum(r["cost_usd"] or 0.0 for r in rows)
        durations = sorted(r["duration_ms"] for r in rows if r["duration_ms"] is not None)

        return {
            "window_seconds": window_seconds,
            "run_count": run_count,
            "completed_count": completed_count,
            "failed_count": failed_count,
            "error_rate": failed_count / run_count,
            "total_cost_usd": total_cost_usd,
            "total_input_tokens": sum(r["input_tokens"] or 0 for r in rows),
            "total_output_tokens": sum(r["output_tokens"] or 0 for r in rows),
            "total_tokens": sum(r["total_tokens"] or 0 for r in rows),
            "total_thinking_tokens": sum(r["thinking_tokens"] or 0 for r in rows),
            "total_cached_input_tokens": sum(r["cached_input_tokens"] or 0 for r in rows),
            "total_thinking_cost_usd": sum(r["thinking_cost_usd"] or 0.0 for r in rows),
            "avg_cost_usd": total_cost_usd / run_count,
            "avg_duration_ms": (sum(durations) / len(durations)) if durations else None,
            "p95_duration_ms": _percentile(durations, 0.95) if durations else None,
        }

    async def get_ai_cost_timeseries(
        self,
        window_seconds: int,
        bucket_seconds: Optional[int] = None,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Per-time-bucket run_count/cost/tokens -- same bucketing shape as
        get_timeseries() (bucket_seconds defaults to window_seconds/30,
        buckets zero-filled so a quiet bucket renders as zero, not gap)."""
        import time as _time

        now_ts = now if now is not None else _time.time()
        if bucket_seconds is None:
            bucket_seconds = max(1, window_seconds // 30)

        cutoff = now_ts - window_seconds
        rows = await self._fetch_all(
            "SELECT status, cost_usd, input_tokens, output_tokens, created_at FROM ai_runs "
            "WHERE created_at >= ?",
            (cutoff,),
        )

        bucket_count = math.ceil(window_seconds / bucket_seconds)
        bucket_run_count = [0] * bucket_count
        bucket_cost = [0.0] * bucket_count
        bucket_input_tokens = [0] * bucket_count
        bucket_output_tokens = [0] * bucket_count
        bucket_errors = [0] * bucket_count
        for row in rows:
            index = int((row["created_at"] - cutoff) // bucket_seconds)
            index = min(max(index, 0), bucket_count - 1)
            bucket_run_count[index] += 1
            bucket_cost[index] += row["cost_usd"] or 0.0
            bucket_input_tokens[index] += row["input_tokens"] or 0
            bucket_output_tokens[index] += row["output_tokens"] or 0
            if row["status"] == "failed":
                bucket_errors[index] += 1

        buckets = [
            {
                "bucket_start": now_ts - window_seconds + i * bucket_seconds,
                "run_count": bucket_run_count[i],
                "cost_usd": bucket_cost[i],
                "input_tokens": bucket_input_tokens[i],
                "output_tokens": bucket_output_tokens[i],
                "error_count": bucket_errors[i],
            }
            for i in range(bucket_count)
        ]
        return {"window_seconds": window_seconds, "bucket_seconds": bucket_seconds, "buckets": buckets}

    async def get_ai_agent_breakdown(self, window_seconds: int, now: Optional[float] = None) -> Dict[str, Any]:
        """Per agent_name (including null, for ad-hoc run_agent() calls with
        no "agent" key), sorted by total_cost_usd descending -- most
        expensive agents first."""
        import time as _time

        now_ts = now if now is not None else _time.time()
        cutoff = now_ts - window_seconds
        rows = await self._fetch_all(
            "SELECT agent_name, status, cost_usd, total_tokens, duration_ms, created_at "
            "FROM ai_runs WHERE created_at >= ?",
            (cutoff,),
        )

        groups: Dict[Optional[str], Dict[str, Any]] = {}
        for row in rows:
            group = groups.setdefault(row["agent_name"], {
                "run_count": 0, "failed_count": 0, "total_cost_usd": 0.0,
                "total_tokens": 0, "durations": [], "last_run": row["created_at"],
            })
            group["run_count"] += 1
            if row["status"] == "failed":
                group["failed_count"] += 1
            group["total_cost_usd"] += row["cost_usd"] or 0.0
            group["total_tokens"] += row["total_tokens"] or 0
            if row["duration_ms"] is not None:
                group["durations"].append(row["duration_ms"])
            if row["created_at"] > group["last_run"]:
                group["last_run"] = row["created_at"]

        agents = []
        for agent_name, group in groups.items():
            durations = sorted(group["durations"])
            run_count = group["run_count"]
            agents.append({
                "agent_name": agent_name,
                "run_count": run_count,
                "total_cost_usd": group["total_cost_usd"],
                "avg_cost_usd": group["total_cost_usd"] / run_count,
                "total_tokens": group["total_tokens"],
                "error_rate": group["failed_count"] / run_count,
                "avg_duration_ms": (sum(durations) / len(durations)) if durations else None,
                "p95_duration_ms": _percentile(durations, 0.95) if durations else None,
                "last_run": group["last_run"],
            })
        agents.sort(key=lambda a: a["total_cost_usd"], reverse=True)

        return {"window_seconds": window_seconds, "agents": agents}

    async def get_ai_model_breakdown(self, window_seconds: int, now: Optional[float] = None) -> Dict[str, Any]:
        """Per (model, provider), same shape as get_ai_agent_breakdown --
        provider is already stored separately on ai_runs, no string
        splitting needed here."""
        import time as _time

        now_ts = now if now is not None else _time.time()
        cutoff = now_ts - window_seconds
        rows = await self._fetch_all(
            "SELECT model, provider, status, cost_usd, total_tokens, duration_ms, created_at "
            "FROM ai_runs WHERE created_at >= ?",
            (cutoff,),
        )

        groups: Dict[tuple, Dict[str, Any]] = {}
        for row in rows:
            key = (row["model"], row["provider"])
            group = groups.setdefault(key, {
                "run_count": 0, "failed_count": 0, "total_cost_usd": 0.0,
                "total_tokens": 0, "durations": [], "last_run": row["created_at"],
            })
            group["run_count"] += 1
            if row["status"] == "failed":
                group["failed_count"] += 1
            group["total_cost_usd"] += row["cost_usd"] or 0.0
            group["total_tokens"] += row["total_tokens"] or 0
            if row["duration_ms"] is not None:
                group["durations"].append(row["duration_ms"])
            if row["created_at"] > group["last_run"]:
                group["last_run"] = row["created_at"]

        models = []
        for (model, provider), group in groups.items():
            durations = sorted(group["durations"])
            run_count = group["run_count"]
            models.append({
                "model": model,
                "provider": provider,
                "run_count": run_count,
                "total_cost_usd": group["total_cost_usd"],
                "avg_cost_usd": group["total_cost_usd"] / run_count,
                "total_tokens": group["total_tokens"],
                "error_rate": group["failed_count"] / run_count,
                "avg_duration_ms": (sum(durations) / len(durations)) if durations else None,
                "p95_duration_ms": _percentile(durations, 0.95) if durations else None,
                "last_run": group["last_run"],
            })
        models.sort(key=lambda m: m["total_cost_usd"], reverse=True)

        return {"window_seconds": window_seconds, "models": models}

    async def get_ai_tool_breakdown(self, window_seconds: int, now: Optional[float] = None) -> Dict[str, Any]:
        """Per tool_name from ai_tool_calls, sorted by call_count
        descending -- most-used tools first."""
        import time as _time

        now_ts = now if now is not None else _time.time()
        cutoff = now_ts - window_seconds
        rows = await self._fetch_all(
            "SELECT tool_name, status, duration_ms FROM ai_tool_calls WHERE created_at >= ?",
            (cutoff,),
        )

        groups: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            group = groups.setdefault(row["tool_name"], {
                "call_count": 0, "failed_count": 0, "blocked_count": 0, "durations": [],
            })
            group["call_count"] += 1
            if row["status"] == "failed":
                group["failed_count"] += 1
            elif row["status"] == "blocked":
                group["blocked_count"] += 1
            if row["duration_ms"] is not None:
                group["durations"].append(row["duration_ms"])

        tools = []
        for tool_name, group in groups.items():
            durations = sorted(group["durations"])
            call_count = group["call_count"]
            succeeded = call_count - group["failed_count"] - group["blocked_count"]
            tools.append({
                "tool_name": tool_name,
                "call_count": call_count,
                "failed_count": group["failed_count"],
                "blocked_count": group["blocked_count"],
                "success_rate": succeeded / call_count,
                "avg_duration_ms": (sum(durations) / len(durations)) if durations else None,
                "p95_duration_ms": _percentile(durations, 0.95) if durations else None,
            })
        tools.sort(key=lambda t: t["call_count"], reverse=True)

        return {"window_seconds": window_seconds, "tools": tools}

    async def get_ai_recent_runs(
        self,
        window_seconds: int,
        limit: int = 20,
        status: Optional[str] = None,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Most recent AI runs in the window, newest first. status narrows
        to one of "completed"/"failed"/"pending_approval"; None returns every
        status."""
        import time as _time

        now_ts = now if now is not None else _time.time()
        cutoff = now_ts - window_seconds
        query = (
            "SELECT run_id, agent_name, model, provider, input_tokens, output_tokens, "
            "total_tokens, thinking_tokens, cached_input_tokens, thinking_cost_usd, cost_usd, duration_ms, turns, "
            "tool_call_count, status, error_code, conversation_id, user_id, created_at FROM ai_runs "
            "WHERE created_at >= ?"
        )
        params: List[Any] = [cutoff]
        if status is not None:
            query += " AND status = ?"
            params.append(status)
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)

        rows = await self._fetch_all(query, tuple(params))
        return {"window_seconds": window_seconds, "runs": rows}

    async def get_mcp_summary(self, window_seconds: int, now: Optional[float] = None) -> Dict[str, Any]:
        """Per MCP server and tool: calls, errors, confirmation forms sent, latency. Busiest
        tools first."""
        import time as _time

        now_ts = now if now is not None else _time.time()
        rows = await self._fetch_all(
            "SELECT server, tool, status, duration_ms FROM mcp_calls WHERE created_at >= ?",
            (now_ts - window_seconds,),
        )
        groups: Dict[tuple, Dict[str, Any]] = {}
        for row in rows:
            group = groups.setdefault((row["server"], row["tool"]), {"calls": 0, "errors": 0, "asked": 0, "durations": []})
            group["calls"] += 1
            if row["status"] == "error":
                group["errors"] += 1
            elif row["status"] == "asked":
                group["asked"] += 1
            if row["duration_ms"] is not None:
                group["durations"].append(row["duration_ms"])
        tools = []
        for (server, tool), group in groups.items():
            durations = sorted(group["durations"])
            tools.append({
                "server": server,
                "tool": tool,
                "call_count": group["calls"],
                "error_count": group["errors"],
                "confirmation_asked_count": group["asked"],
                "avg_duration_ms": (sum(durations) / len(durations)) if durations else None,
                "p95_duration_ms": _percentile(durations, 0.95) if durations else None,
            })
        tools.sort(key=lambda t: t["call_count"], reverse=True)
        return {"window_seconds": window_seconds, "tools": tools}

    async def get_mcp_recent_calls(
        self, window_seconds: int, limit: int, server: Optional[str] = None,
        status: Optional[str] = None, now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Most recent MCP tool calls, newest first, optionally for one server or status."""
        import time as _time

        now_ts = now if now is not None else _time.time()
        query = f"SELECT {', '.join(_MCP_CALL_COLUMNS)} FROM mcp_calls WHERE created_at >= ?"
        params: List[Any] = [now_ts - window_seconds]
        if server is not None:
            query += " AND server = ?"
            params.append(server)
        if status is not None:
            query += " AND status = ?"
            params.append(status)
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        return {"window_seconds": window_seconds, "calls": await self._fetch_all(query, tuple(params))}

    async def get_audit_events(
        self, window_seconds: int, limit: int, event_type: Optional[str] = None,
        before: Optional[float] = None, now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Audit events in the window, newest first. event_type matches that type and the
        types under it ("auth.login": auth.login.success and .failure). before (a created_at)
        pages to older events."""
        now_ts = now if now is not None else time.time()
        query = f"SELECT {', '.join(_AUDIT_EVENT_COLUMNS)} FROM audit_events WHERE created_at >= ?"
        params: List[Any] = [now_ts - window_seconds]
        if event_type is not None:
            # substr, not LIKE: "_" in a type name (account_closed) is a LIKE wildcard.
            query += " AND (event_type = ? OR substr(event_type, 1, ?) = ?)"
            params += [event_type, len(event_type) + 1, event_type + "."]
        if before is not None:
            query += " AND created_at < ?"
            params.append(before)
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        events = await self._fetch_all(query, tuple(params))
        for event in events:
            event["metadata"] = json.loads(event["metadata"]) if event["metadata"] else None
        return {"window_seconds": window_seconds, "events": events}

    async def get_ai_run_detail(self, run_id: str) -> Dict[str, Any]:
        run_row = await self._fetch_one(
            "SELECT run_id, agent_name, model, provider, input_tokens, output_tokens, "
            "total_tokens, thinking_tokens, cached_input_tokens, thinking_cost_usd, cost_usd, duration_ms, turns, "
            "tool_call_count, status, error_code, conversation_id, user_id, created_at FROM ai_runs "
            "WHERE run_id = ?",
            (run_id,),
        )
        tool_calls = await self._fetch_all(
            "SELECT tool_name, duration_ms, status, error_message, created_at FROM ai_tool_calls "
            "WHERE run_id = ? ORDER BY created_at",
            (run_id,),
        )
        return {"run": run_row, "tool_calls": tool_calls}

    async def evaluate_ai_metric(
        self, metric: str, window_seconds: int, now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Ad-hoc AI aggregate for one alert-rule check, same role as
        evaluate_metric() for RED metrics. Zero-sample windows return 0.0
        (no runs is a well-defined, comparable reading, same convention as
        evaluate_metric's rate/count metrics)."""
        import time as _time

        now_ts = now if now is not None else _time.time()
        cutoff = now_ts - window_seconds
        rows = await self._fetch_all(
            "SELECT status, cost_usd, total_tokens FROM ai_runs "
            "WHERE created_at >= ? AND created_at <= ?",
            (cutoff, now_ts),
        )
        sample_count = len(rows)

        if metric == "ai_cost_rate":
            total_cost = sum(r["cost_usd"] or 0.0 for r in rows)
            return {"value": total_cost / window_seconds, "sample_count": sample_count}
        if metric == "ai_error_rate":
            failed = sum(1 for r in rows if r["status"] == "failed")
            value = (failed / sample_count) if sample_count else 0.0
            return {"value": value, "sample_count": sample_count}
        if metric == "ai_token_rate":
            total_tokens = sum(r["total_tokens"] or 0 for r in rows)
            return {"value": total_tokens / window_seconds, "sample_count": sample_count}
        raise ValueError(f"unsupported AI metric: {metric}")

    # ------------------------------------------------------------------ #
    # Fetch helpers -- rows as plain dicts, ready for json.dumps()
    # ------------------------------------------------------------------ #

    async def _fetch_one(self, sql: str, params: tuple = ()) -> Optional[Dict[str, Any]]:
        async with self._conn.execute(sql, params) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row is not None else None

    async def _fetch_all(self, sql: str, params: tuple = ()) -> List[Dict[str, Any]]:
        async with self._conn.execute(sql, params) as cursor:
            rows = await cursor.fetchall()
        return [dict(row) for row in rows]

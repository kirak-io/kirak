# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
SQLite database driver using the standard library sqlite3.

sqlite3 is blocking, so each pooled connection has its own thread that runs its
statements. A writer waiting for the lock (busy_timeout) blocks only its own thread,
never the one the lock holder needs to commit; on a shared thread pool, enough waiting
writers would take every thread and the holder could not finish. A pooled connection
is used by one task at a time, so a transaction never interleaves with another
request's statements. WAL mode lets readers run while one writer holds the lock.

Values: SQLite has no date, boolean or decimal types. Parameters are stored as text
(datetime, date, Decimal, dict, list) or 0/1 (bool), and rows are decoded by the
column's declared type (the DDL from `kirak db` declares TIMESTAMP, DATE, BOOLEAN and
DECIMAL), so a timestamp column reads back as a datetime, as on MySQL and PostgreSQL.
DECIMAL columns store numbers as SQLite integers or floats: about 15 significant digits.
sqlite3 keeps converters per process: these replace its deprecated default "date" and
"timestamp" converters for every connection opened with detect_types.
"""

import asyncio
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

from ..base import DatabaseDriver, Dialect, UnifiedConnection, UnifiedCursor
from ..dialects.sqlite import SQLiteDialect
from ..exceptions import ConnectionError, wrap_database_error
from ...utils.query_timing import record_db_time

# RETURNING needs 3.35.
MIN_SQLITE_VERSION = (3, 35, 0)
BUSY_TIMEOUT_MS = 5000
MEMORY_DATABASE = ":memory:"

# The text form of SQLite's CURRENT_TIMESTAMP (UTC). Kirak's timestamp columns hold naive UTC.
TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"


def _encode_param(value: Any) -> Any:
    """One query parameter as a value SQLite stores (str, int, float, bytes or None)."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        text = value.strftime(TIMESTAMP_FORMAT)
        return f"{text}.{value.microsecond:06d}" if value.microsecond else text
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return value


def _encode_params(params: Optional[Tuple]) -> Tuple:
    if not params:
        return ()
    return tuple(_encode_param(p) for p in params)


def _decode_timestamp(raw: bytes) -> Any:
    text = raw.decode()
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return text


def _decode_date(raw: bytes) -> Any:
    text = raw.decode()
    try:
        return date.fromisoformat(text)
    except ValueError:
        return text


def _decode_boolean(raw: bytes) -> Any:
    text = raw.decode()
    if text in ("0", "1"):
        return text == "1"
    return text


def _decode_decimal(raw: bytes) -> Any:
    text = raw.decode()
    try:
        return Decimal(text)
    except InvalidOperation:
        return text


sqlite3.register_converter("TIMESTAMP", _decode_timestamp)
sqlite3.register_converter("DATE", _decode_date)
sqlite3.register_converter("BOOLEAN", _decode_boolean)
sqlite3.register_converter("DECIMAL", _decode_decimal)


def _unicode_lower(value: Any) -> Any:
    return value.lower() if isinstance(value, str) else value


def _open(path: str) -> sqlite3.Connection:
    # isolation_level=None: autocommit; transactions are explicit BEGIN / COMMIT.
    # PARSE_COLNAMES: a computed column aliased "name [TYPE]" is decoded as TYPE (Dialect.typed_alias).
    conn = sqlite3.connect(
        path, isolation_level=None, check_same_thread=False,
        detect_types=sqlite3.PARSE_DECLTYPES | sqlite3.PARSE_COLNAMES,
    )
    conn.row_factory = sqlite3.Row
    conn.create_function("lower", 1, _unicode_lower, deterministic=True)
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def _run(conn: sqlite3.Connection, query: str, params: Tuple) -> Tuple[List[Dict[str, Any]], int, Optional[int]]:
    cursor = conn.execute(query, params)
    if cursor.description is None:
        return [], cursor.rowcount, cursor.lastrowid
    rows = [dict(row) for row in cursor.fetchall()]
    return rows, len(rows), cursor.lastrowid


class _Worker:
    """One pooled connection and the thread that runs everything on it."""

    def __init__(self, path: str):
        self._path = path
        self._thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="kirak-sqlite")
        self.connection: Optional[sqlite3.Connection] = None

    async def run(self, fn: Any, *args: Any) -> Any:
        return await asyncio.get_running_loop().run_in_executor(self._thread, fn, *args)

    async def open(self) -> None:
        self.connection = await self.run(_open, self._path)

    async def close(self) -> None:
        if self.connection is not None:
            await self.run(self.connection.close)
        self._thread.shutdown(wait=False)


class SQLiteCursor(UnifiedCursor):
    """
    Unified cursor for sqlite3. Like the PostgreSQL cursor, it runs the statement and
    keeps every result row.
    """

    def __init__(self, worker: _Worker):
        self._worker = worker
        self._results: List[Dict[str, Any]] = []
        self._result_index = 0
        self._rowcount = 0
        self._lastrowid: Optional[int] = None

    async def execute(self, query: str, params: Tuple = None) -> None:
        start = time.perf_counter()
        try:
            self._results, self._rowcount, self._lastrowid = await self._worker.run(
                _run, self._worker.connection, query, _encode_params(params)
            )
            self._result_index = 0
        except Exception as e:
            raise wrap_database_error(e, "sqlite")
        finally:
            record_db_time((time.perf_counter() - start) * 1000)

    async def fetchone(self) -> Optional[Dict[str, Any]]:
        if self._result_index >= len(self._results):
            return None
        row = self._results[self._result_index]
        self._result_index += 1
        return row

    async def fetchall(self) -> List[Dict[str, Any]]:
        remaining = self._results[self._result_index:]
        self._result_index = len(self._results)
        return remaining

    async def fetchmany(self, size: int) -> List[Dict[str, Any]]:
        end_index = min(self._result_index + size, len(self._results))
        rows = self._results[self._result_index:end_index]
        self._result_index = end_index
        return rows

    @property
    def lastrowid(self) -> Optional[int]:
        return self._lastrowid

    @property
    def rowcount(self) -> int:
        return self._rowcount


class SQLiteConnection(UnifiedConnection):

    def __init__(self, worker: _Worker):
        self._worker = worker
        self._depth = 0

    @asynccontextmanager
    async def cursor(self) -> AsyncIterator[UnifiedCursor]:
        yield SQLiteCursor(self._worker)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        """A transaction that takes the write lock when it begins (BEGIN IMMEDIATE), so what
        it reads cannot change before it commits. A nested block is a savepoint, as with
        asyncpg."""
        savepoint = f"kirak_sp_{self._depth}"
        outermost = self._depth == 0
        await self.execute("BEGIN IMMEDIATE" if outermost else f"SAVEPOINT {savepoint}")
        self._depth += 1
        try:
            yield
        except BaseException:
            self._depth -= 1
            if outermost:
                await self.execute("ROLLBACK")
            else:
                await self.execute(f"ROLLBACK TO {savepoint}")
                await self.execute(f"RELEASE {savepoint}")
            raise
        self._depth -= 1
        await self.execute("COMMIT" if outermost else f"RELEASE {savepoint}")

    async def execute(self, query: str, params: Tuple = None) -> Any:
        cursor = SQLiteCursor(self._worker)
        await cursor.execute(query, params)
        return cursor


class SQLiteDriver(DatabaseDriver):
    """
    SQLite driver. Config "database" is the path of the database file (created when it
    does not exist); a relative path is relative to the working directory. The pool opens
    pool_max connections to it.
    """

    def __init__(self, config: Dict[str, Any]):
        super().__init__(config)
        self._dialect = SQLiteDialect()
        self._workers: List[_Worker] = []

    @property
    def dialect(self) -> Dialect:
        return self._dialect

    async def connect(self) -> None:
        if self._pool is not None:
            return
        if sqlite3.sqlite_version_info < MIN_SQLITE_VERSION:
            needed = ".".join(str(part) for part in MIN_SQLITE_VERSION)
            raise ConnectionError(
                f"Kirak needs SQLite {needed} or newer; this Python's sqlite3 module uses {sqlite3.sqlite_version}."
            )
        path = self._config.get("database") or ""
        if not path or path == MEMORY_DATABASE:
            # Each connection to ":memory:" would be its own empty database.
            raise ConnectionError("database.name must be the path of the SQLite database file")

        workers = [_Worker(path) for _ in range(self._config.get("pool_max", 10))]
        try:
            for worker in workers:
                await worker.open()
        except sqlite3.Error as e:
            for worker in workers:
                await worker.close()
            raise ConnectionError(f"Failed to open SQLite database {path!r}: {e}", e)
        pool: asyncio.Queue = asyncio.Queue()
        for worker in workers:
            pool.put_nowait(worker)
        self._workers = workers
        self._pool = pool

    async def disconnect(self) -> None:
        if self._pool is None:
            return
        for worker in self._workers:
            await worker.close()
        self._workers = []
        self._pool = None

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[UnifiedConnection]:
        if self._pool is None:
            raise ConnectionError("Database pool not initialized. Call connect() first.")
        pool = self._pool
        worker = await pool.get()
        try:
            yield SQLiteConnection(worker)
        finally:
            # A transaction left open (the task was cancelled while it ran) would keep the
            # write lock and hand its uncommitted changes to the next user.
            if worker.connection.in_transaction:
                await worker.run(worker.connection.rollback)
            pool.put_nowait(worker)

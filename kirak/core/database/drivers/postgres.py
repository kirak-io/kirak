# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
PostgreSQL database driver using asyncpg.
"""

import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, AsyncIterator, Tuple

from ..base import DatabaseDriver, Dialect, UnifiedConnection, UnifiedCursor
from ..dialects.postgres import PostgresDialect
from ..exceptions import wrap_database_error, ConnectionError
from ...exceptions import DatabaseReadOnlyError, DatabaseWriteDeniedError, TransactionAbortedError
from ...utils.query_timing import record_db_time

# SQLSTATE in_failed_sql_transaction: a statement sent after the transaction was aborted.
IN_FAILED_SQL_TRANSACTION = "25P02"
# SQLSTATE read_only_sql_transaction: a write on a database or session set read-only.
READ_ONLY_SQL_TRANSACTION = "25006"
# SQLSTATE insufficient_privilege: on a write, the role's write privilege is revoked.
INSUFFICIENT_PRIVILEGE = "42501"
_WRITE_VERBS = ("INSERT", "UPDATE", "DELETE")


def _is_write(query: str) -> bool:
    return query.lstrip()[:6].upper() in _WRITE_VERBS

# asyncpg is imported lazily to allow the package to be imported
# even when asyncpg is not installed

# The TIMESTAMP (without time zone) wire format: microseconds since 2000-01-01, with
# PostgreSQL's infinity values standing for asyncpg's max and min datetimes.
_PG_EPOCH = datetime(2000, 1, 1)
_PG_INFINITY = 0x7FFFFFFFFFFFFFFF
_PG_NEGATIVE_INFINITY = -0x8000000000000000
_INFINITY_DATETIME = datetime(9999, 12, 31, 23, 59, 59, 999999)
_NEGATIVE_INFINITY_DATETIME = datetime(1, 1, 1)
_MICROSECOND = timedelta(microseconds=1)


def _encode_timestamp(value: Any) -> Tuple[int]:
    """A TIMESTAMP parameter, as asyncpg's own codec encodes it, except that a
    timezone-aware datetime is converted to UTC instead of being refused. Kirak's
    TIMESTAMP columns (created_at, and every "datetime" field) hold UTC, and code
    throughout Kirak writes datetime.now(timezone.utc); asyncpg alone rejects that."""
    if not isinstance(value, datetime):
        if not isinstance(value, date):
            raise TypeError(f"expected a datetime.date or datetime.datetime instance, got {type(value).__name__!r}")
        value = datetime(value.year, value.month, value.day)
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    if value == _INFINITY_DATETIME:
        return (_PG_INFINITY,)
    if value == _NEGATIVE_INFINITY_DATETIME:
        return (_PG_NEGATIVE_INFINITY,)
    return ((value - _PG_EPOCH) // _MICROSECOND,)


def _decode_timestamp(value: Tuple[int]) -> datetime:
    """A TIMESTAMP value, as asyncpg's own codec decodes it (a naive datetime)."""
    microseconds = value[0]
    if microseconds == _PG_INFINITY:
        return _INFINITY_DATETIME
    if microseconds == _PG_NEGATIVE_INFINITY:
        return _NEGATIVE_INFINITY_DATETIME
    return _PG_EPOCH + timedelta(microseconds=microseconds)


async def _init_connection(conn: Any) -> None:
    """Runs on each new pooled connection. Only TIMESTAMP gets the codec: asyncpg reads a
    naive datetime for TIMESTAMPTZ as local time, so TIMESTAMPTZ keeps its own codec.
    UUID is read as a string, as MySQL's CHAR(36) is: asyncpg's uuid.UUID is not
    JSON-serializable, so every read of a uuid field would fail."""
    await conn.set_type_codec(
        "timestamp", schema="pg_catalog", encoder=_encode_timestamp, decoder=_decode_timestamp, format="tuple",
    )
    await conn.set_type_codec("uuid", schema="pg_catalog", encoder=str, decoder=str, format="text")


async def _reset_connection(conn: Any) -> None:
    """Runs when a connection goes back to the pool, after asyncpg has rolled back any open
    transaction. asyncpg's default also sends a reset query (advisory locks, cursors,
    LISTEN, SET), one round trip per release; Kirak leaves none of that session state."""


class PostgresCursor(UnifiedCursor):
    """
    Unified cursor wrapper for asyncpg.

    Note: asyncpg doesn't use traditional cursors. Instead, it returns
    results directly from connection methods. This class simulates
    cursor behavior by storing results internally.
    """

    def __init__(self, connection, owner: Optional["PostgresConnection"] = None):
        self._connection = connection
        # The PostgresConnection whose transaction a failed statement aborts.
        self._owner = owner
        self._results: List[Dict[str, Any]] = []
        self._result_index: int = 0
        self._rowcount: int = 0

    async def execute(self, query: str, params: Tuple = None) -> None:
        """
        Execute a query with optional parameters.

        For SELECT queries, results are stored internally.
        For INSERT/UPDATE/DELETE, rowcount is captured.
        """
        start = time.perf_counter()
        try:
            # asyncpg uses $1, $2, etc. and takes params as *args
            args = params if params else ()

            # Detect query type
            query_upper = query.strip().upper()

            if query_upper.startswith("SELECT") or "RETURNING" in query_upper:
                # Fetch query - store results
                records = await self._connection.fetch(query, *args)
                self._results = [dict(record) for record in records]
                self._result_index = 0
                self._rowcount = len(self._results)
            else:
                # Execute query (INSERT/UPDATE/DELETE without RETURNING)
                result = await self._connection.execute(query, *args)
                # asyncpg returns string like "DELETE 5" or "UPDATE 3"
                self._results = []
                self._result_index = 0
                # Parse rowcount from result string
                if result:
                    parts = result.split()
                    if len(parts) >= 2 and parts[-1].isdigit():
                        self._rowcount = int(parts[-1])
                    else:
                        self._rowcount = 0
                else:
                    self._rowcount = 0

        except Exception as e:
            if self._owner is not None:
                self._owner._statement_failed = True
            if getattr(e, "sqlstate", None) == IN_FAILED_SQL_TRANSACTION:
                raise TransactionAbortedError() from e
            if getattr(e, "sqlstate", None) == READ_ONLY_SQL_TRANSACTION:
                raise DatabaseReadOnlyError() from e
            if getattr(e, "sqlstate", None) == INSUFFICIENT_PRIVILEGE and _is_write(query):
                raise DatabaseWriteDeniedError() from e
            raise wrap_database_error(e, "postgres")
        finally:
            record_db_time((time.perf_counter() - start) * 1000)

    async def fetchone(self) -> Optional[Dict[str, Any]]:
        """Fetch a single row as a dictionary."""
        start = time.perf_counter()
        try:
            if self._result_index < len(self._results):
                row = self._results[self._result_index]
                self._result_index += 1
                return row
            return None
        finally:
            record_db_time((time.perf_counter() - start) * 1000)

    async def fetchall(self) -> List[Dict[str, Any]]:
        """Fetch all remaining rows as dictionaries."""
        start = time.perf_counter()
        try:
            remaining = self._results[self._result_index:]
            self._result_index = len(self._results)
            return remaining
        finally:
            record_db_time((time.perf_counter() - start) * 1000)

    async def fetchmany(self, size: int) -> List[Dict[str, Any]]:
        """Fetch up to `size` rows as dictionaries."""
        start = time.perf_counter()
        try:
            end_index = min(self._result_index + size, len(self._results))
            rows = self._results[self._result_index:end_index]
            self._result_index = end_index
            return rows
        finally:
            record_db_time((time.perf_counter() - start) * 1000)

    @property
    def lastrowid(self) -> Optional[int]:
        """
        Return the ID of the last inserted row.

        Note: PostgreSQL doesn't support lastrowid. Use INSERT...RETURNING instead.
        This always returns None for PostgreSQL.
        """
        return None

    @property
    def rowcount(self) -> int:
        """Return the number of rows affected by the last operation."""
        return self._rowcount


class PostgresConnection(UnifiedConnection):
    """
    Unified connection wrapper for asyncpg connection.
    """

    def __init__(self, connection):
        self._connection = connection
        self._statement_failed = False

    @asynccontextmanager
    async def cursor(self) -> AsyncIterator[UnifiedCursor]:
        """Create a cursor-like context manager."""
        yield PostgresCursor(self._connection, owner=self)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        """Create a transaction context manager. After a failed statement PostgreSQL turns
        the COMMIT into a rollback without an error: a block that caught the failure and
        ended normally raises TransactionAbortedError instead of reporting success."""
        async with self._connection.transaction():
            self._statement_failed = False
            yield
            if self._statement_failed:
                raise TransactionAbortedError()

    async def execute(self, query: str, params: Tuple = None) -> Any:
        """Execute a query directly on the connection."""
        cursor = PostgresCursor(self._connection, owner=self)
        await cursor.execute(query, params)
        return cursor


class PostgresDriver(DatabaseDriver):
    """
    PostgreSQL database driver using asyncpg connection pool.
    """

    def __init__(self, config: Dict[str, Any]):
        super().__init__(config)
        self._dialect = PostgresDialect()

    @property
    def dialect(self) -> Dialect:
        """Return the PostgreSQL dialect."""
        return self._dialect

    async def connect(self) -> None:
        """Establish connection pool to PostgreSQL database."""
        if self._pool is not None:
            return

        try:
            import asyncpg
        except ImportError as e:
            from ..factory import missing_driver_message
            raise ImportError(missing_driver_message("PostgreSQL", "asyncpg", "postgres")) from e

        try:
            self._pool = await asyncpg.create_pool(
                host=self._config.get("host", "localhost"),
                port=self._config.get("port", self._dialect.default_port),
                user=self._config.get("user", "postgres"),
                password=self._config.get("password", ""),
                database=self._config.get("database", ""),
                min_size=self._config.get("pool_min", 1),
                max_size=self._config.get("pool_max", 10),
                init=_init_connection,
                reset=_reset_connection,
            )
        except Exception as e:
            raise ConnectionError(f"Failed to connect to PostgreSQL: {e}", e)

    async def disconnect(self) -> None:
        """Close all connections in the pool."""
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[UnifiedConnection]:
        """Acquire a connection from the pool."""
        if self._pool is None:
            raise ConnectionError("Database pool not initialized. Call connect() first.")

        async with self._pool.acquire() as conn:
            yield PostgresConnection(conn)

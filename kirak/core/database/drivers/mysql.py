# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
MySQL database driver using asyncmy.
"""

import time
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional, AsyncIterator, Tuple

import asyncmy
import asyncmy.cursors
from asyncmy.constants import FIELD_TYPE

from ..base import DatabaseDriver, Dialect, UnifiedConnection, UnifiedCursor
from ..dialects.mysql import MySQLDialect
from ..exceptions import wrap_database_error, ConnectionError
from ...utils.query_timing import record_db_time


# A boolean column is TINYINT(1): MySQL reports its display width, 1, as the column length.
_BOOLEAN_LENGTH = 1


def _boolean_columns(description: Optional[Tuple]) -> List[str]:
    """The result columns that are booleans, read as bool as on PostgreSQL and SQLite rather
    than as MySQL's 0 / 1. Expressions (a + 0, c > 1) and aggregates have other types."""
    return [
        column[0] for column in (description or ())
        if column[1] == FIELD_TYPE.TINY and column[3] == _BOOLEAN_LENGTH
    ]


class MySQLCursor(UnifiedCursor):
    """
    Unified cursor wrapper for asyncmy cursor.
    """

    def __init__(self, cursor):
        self._cursor = cursor
        self._lastrowid: Optional[int] = None
        self._rowcount: int = 0
        self._boolean_columns: List[str] = []

    def _decode(self, row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if row is None or not self._boolean_columns:
            return row
        for column in self._boolean_columns:
            if row[column] is not None:
                row[column] = bool(row[column])
        return row

    async def execute(self, query: str, params: Tuple = None) -> None:
        """Execute a query with optional parameters."""
        start = time.perf_counter()
        try:
            await self._cursor.execute(query, params)
            self._lastrowid = self._cursor.lastrowid
            self._rowcount = self._cursor.rowcount
            self._boolean_columns = _boolean_columns(self._cursor.description)
        except Exception as e:
            raise wrap_database_error(e, "mysql")
        finally:
            record_db_time((time.perf_counter() - start) * 1000)

    async def fetchone(self) -> Optional[Dict[str, Any]]:
        """Fetch a single row as a dictionary."""
        start = time.perf_counter()
        try:
            return self._decode(await self._cursor.fetchone())
        except Exception as e:
            raise wrap_database_error(e, "mysql")
        finally:
            record_db_time((time.perf_counter() - start) * 1000)

    async def fetchall(self) -> List[Dict[str, Any]]:
        """Fetch all remaining rows as dictionaries."""
        start = time.perf_counter()
        try:
            # asyncmy returns () when there are no rows
            return [self._decode(row) for row in await self._cursor.fetchall()]
        except Exception as e:
            raise wrap_database_error(e, "mysql")
        finally:
            record_db_time((time.perf_counter() - start) * 1000)

    async def fetchmany(self, size: int) -> List[Dict[str, Any]]:
        """Fetch up to `size` rows as dictionaries."""
        start = time.perf_counter()
        try:
            return [self._decode(row) for row in await self._cursor.fetchmany(size)]
        except Exception as e:
            raise wrap_database_error(e, "mysql")
        finally:
            record_db_time((time.perf_counter() - start) * 1000)

    @property
    def lastrowid(self) -> Optional[int]:
        """Return the ID of the last inserted row."""
        return self._lastrowid

    @property
    def rowcount(self) -> int:
        """Return the number of rows affected by the last operation."""
        return self._rowcount


class MySQLConnection(UnifiedConnection):
    """
    Unified connection wrapper for asyncmy connection.
    """

    def __init__(self, connection):
        self._connection = connection

    @asynccontextmanager
    async def cursor(self) -> AsyncIterator[UnifiedCursor]:
        """Create a cursor context manager that returns dict rows."""
        async with self._connection.cursor(asyncmy.cursors.DictCursor) as cur:
            yield MySQLCursor(cur)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        """
        Create a transaction context manager.

        Note: asyncmy connections are in autocommit mode by default.
        We need to explicitly start/commit/rollback transactions.
        """
        try:
            await self._connection.begin()
            yield
            await self._connection.commit()
        except Exception:
            await self._connection.rollback()
            raise

    async def execute(self, query: str, params: Tuple = None) -> Any:
        """Execute a query directly on the connection."""
        async with self.cursor() as cur:
            await cur.execute(query, params)
            return cur


class MySQLDriver(DatabaseDriver):
    """
    MySQL database driver using asyncmy connection pool.
    """

    def __init__(self, config: Dict[str, Any]):
        super().__init__(config)
        self._dialect = MySQLDialect()

    @property
    def dialect(self) -> Dialect:
        """Return the MySQL dialect."""
        return self._dialect

    async def connect(self) -> None:
        """Establish connection pool to MySQL database."""
        if self._pool is not None:
            return

        try:
            self._pool = await asyncmy.create_pool(
                host=self._config.get("host", "localhost"),
                port=self._config.get("port", self._dialect.default_port),
                user=self._config.get("user", "root"),
                password=self._config.get("password", ""),
                db=self._config.get("database", ""),
                minsize=self._config.get("pool_min", 1),
                maxsize=self._config.get("pool_max", 10),
                autocommit=True,
                pool_recycle=self._config.get("pool_recycle", 3600),
            )
        except Exception as e:
            raise ConnectionError(f"Failed to connect to MySQL: {e}", e)

    async def disconnect(self) -> None:
        """Close all connections in the pool."""
        if self._pool is not None:
            self._pool.close()
            await self._pool.wait_closed()
            self._pool = None

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[UnifiedConnection]:
        """Acquire a connection from the pool."""
        if self._pool is None:
            raise ConnectionError("Database pool not initialized. Call connect() first.")

        async with self._pool.acquire() as conn:
            yield MySQLConnection(conn)

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
A database without transactions, for testing Kirak's code paths for one (the dialect's
supports_transactions is False): SQLite whose connections refuse transaction() and run several statements atomically only through
batch(), with at most 100 bound parameters per statement.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, List, Optional, Sequence, Tuple

from kirak.cli.runner import tracking_table_sql
from kirak.core.database.base import UnifiedConnection, UnifiedCursor
from kirak.core.database.dialects.sqlite import SQLiteDialect
from kirak.core.database.drivers.sqlite import SQLiteDriver
from kirak.core.database.exceptions import TransactionNotSupportedError

MAX_BOUND_PARAMETERS = 100


class NoTransactionDialect(SQLiteDialect):

    @property
    def max_params(self) -> int:
        return MAX_BOUND_PARAMETERS

    @property
    def supports_transactions(self) -> bool:
        return False


class NoTransactionConnection(UnifiedConnection):

    def __init__(self, conn: UnifiedConnection):
        self._conn = conn

    @asynccontextmanager
    async def cursor(self) -> AsyncIterator[UnifiedCursor]:
        async with self._conn.cursor() as cur:
            yield cur

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        raise TransactionNotSupportedError("This database has no transactions: use batch()")
        yield  # pragma: no cover  (makes this a generator for asynccontextmanager)

    async def execute(self, query: str, params: Tuple = None) -> Any:
        return await self._conn.execute(query, params)

    async def batch(self, statements: Sequence[Tuple[str, Optional[Tuple]]]) -> List[Any]:
        """All statements or none; a cursor per statement."""
        async with self._conn.transaction():
            return [await self._conn.execute(query, params) for query, params in statements]


class NoTransactionDriver(SQLiteDriver):

    def __init__(self, config):
        super().__init__(config)
        self._dialect = NoTransactionDialect()

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[UnifiedConnection]:
        async with super().acquire() as conn:
            yield NoTransactionConnection(conn)


def driver(path: Path) -> NoTransactionDriver:
    """A driver on the SQLite file at path (connect() it)."""
    return NoTransactionDriver({"database": str(path)})


async def apply_batch(driver: NoTransactionDriver, version: str, name: str, statements: List[str]) -> bool:
    """A migration's statements and its kirak_migrations row in one batch(), as a deploy target without
    transactions applies them (Kirak Studio's D1 adapter): all or none. False when version is already applied."""
    async with driver.acquire() as conn:
        await conn.execute(tracking_table_sql("sqlite"))
        cur = await conn.execute("SELECT 1 AS applied FROM kirak_migrations WHERE version = ?1", (version,))
        if await cur.fetchall():
            return False
        record = ("INSERT INTO kirak_migrations (version, name, checksum) VALUES (?1, ?2, ?3)",
                  (version, name, version))
        await conn.batch([(statement, None) for statement in statements] + [record])
    return True

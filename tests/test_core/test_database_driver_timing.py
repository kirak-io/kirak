# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Tests that PostgresCursor/MySQLCursor record DB round-trip time via
query_timing.record_db_time.

Both cursor classes take an already-constructed driver connection/cursor
object, so these are testable without the real asyncpg/asyncmy packages
installed -- only a fake exposing the handful of methods each wrapper calls.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

import kirak.core.database.drivers.mysql as mysql_driver
import kirak.core.database.drivers.postgres as postgres_driver
import kirak.core.utils.query_timing as query_timing
from kirak.core.database.drivers.mysql import MySQLCursor
from kirak.core.database.drivers.postgres import PostgresCursor
from kirak.core.utils.query_timing import consume_db_time, reset_db_time
from kirak.middleware.request_context import clear_request_context, set_request_id


def _recorded(monkeypatch, driver_module):
    """Capture each record_db_time call: the fetch paths are near-instant on a fake
    driver, so the recorded time itself cannot tell timed from untimed."""
    calls = []
    monkeypatch.setattr(driver_module, "record_db_time", calls.append)
    return calls


@pytest.fixture(autouse=True)
def _isolated_request_context():
    clear_request_context()
    query_timing._db_time._stacks.clear()
    query_timing._db_time._started_at.clear()
    set_request_id("r1")
    reset_db_time()
    yield
    clear_request_context()
    query_timing._db_time._stacks.clear()
    query_timing._db_time._started_at.clear()


class TestPostgresCursorTiming:
    def _cursor(self, fetch_return=None, execute_return="INSERT 0 1"):
        connection = MagicMock()
        connection.fetch = AsyncMock(return_value=fetch_return or [])
        connection.execute = AsyncMock(return_value=execute_return)
        return PostgresCursor(connection)

    async def test_execute_select_records_time(self):
        cursor = self._cursor(fetch_return=[])
        await cursor.execute("SELECT * FROM users")
        assert consume_db_time() > 0.0

    async def test_execute_insert_records_time(self):
        cursor = self._cursor()
        await cursor.execute("INSERT INTO users (id) VALUES ($1)", (1,))
        assert consume_db_time() > 0.0

    async def test_execute_records_time_even_on_exception(self):
        connection = MagicMock()
        connection.fetch = AsyncMock(side_effect=RuntimeError("boom"))
        cursor = PostgresCursor(connection)
        with pytest.raises(Exception):
            await cursor.execute("SELECT * FROM users")
        assert consume_db_time() > 0.0

    async def test_fetchone_fetchall_fetchmany_each_record_time(self, monkeypatch):
        # asyncpg does its I/O inside execute(), so fetch*() only drains a list --
        # still recorded so every driver times all four methods the same way.
        cursor = self._cursor(fetch_return=[{"id": 1}, {"id": 2}, {"id": 3}])
        await cursor.execute("SELECT * FROM users")
        calls = _recorded(monkeypatch, postgres_driver)

        await cursor.fetchone()
        await cursor.fetchmany(1)
        await cursor.fetchall()
        assert len(calls) == 3


class TestMySQLCursorTiming:
    def _cursor(self):
        raw = MagicMock()
        raw.execute = AsyncMock(return_value=None)
        raw.fetchone = AsyncMock(return_value={"id": 1})
        raw.fetchall = AsyncMock(return_value=[{"id": 1}])
        raw.fetchmany = AsyncMock(return_value=[{"id": 1}])
        raw.lastrowid = 1
        raw.rowcount = 1
        return MySQLCursor(raw), raw

    async def test_execute_records_time(self):
        cursor, _ = self._cursor()
        await cursor.execute("SELECT 1")
        assert consume_db_time() > 0.0

    async def test_execute_records_time_even_on_exception(self):
        cursor, raw = self._cursor()
        raw.execute = AsyncMock(side_effect=RuntimeError("boom"))
        with pytest.raises(Exception):
            await cursor.execute("SELECT 1")
        assert consume_db_time() > 0.0

    async def test_fetchone_records_time(self, monkeypatch):
        cursor, _ = self._cursor()
        calls = _recorded(monkeypatch, mysql_driver)
        await cursor.fetchone()
        assert len(calls) == 1

    async def test_fetchall_records_time(self, monkeypatch):
        cursor, _ = self._cursor()
        calls = _recorded(monkeypatch, mysql_driver)
        await cursor.fetchall()
        assert len(calls) == 1

    async def test_fetchmany_records_time(self, monkeypatch):
        cursor, _ = self._cursor()
        calls = _recorded(monkeypatch, mysql_driver)
        await cursor.fetchmany(5)
        assert len(calls) == 1

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Search matches regardless of case on every database. LIKE is case-insensitive under
MySQL's default collation but case-sensitive on PostgreSQL, so search uses the dialect's
case-insensitive condition."""
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from kirak.core.database.dialects.mysql import MySQLDialect
from kirak.core.database.dialects.postgres import PostgresDialect
from kirak.core.operations.search import _search

MODEL = {
    "table": "categories",
    "schema": {
        "name": {"type": "string", "searchable": True},
        "description": {"type": "text", "searchable": True},
    },
    "access": {"search": [{"role": "*"}]},
}


class _RecordingCursor:
    def __init__(self, statements):
        self.statements = statements

    async def execute(self, sql, params=None):
        self.statements.append(sql)

    async def fetchall(self):
        return []


def _kirak(dialect, statements):
    @asynccontextmanager
    async def cursor():
        yield _RecordingCursor(statements)

    @asynccontextmanager
    async def acquire():
        yield SimpleNamespace(cursor=cursor)

    db = SimpleNamespace(dialect=dialect, acquire=acquire)
    return SimpleNamespace(models={"categories": MODEL}, db=db, logger=logging.getLogger("test"),
                           manifest=SimpleNamespace(cache=None))


async def _search_sql(dialect):
    statements = []
    await _search(_kirak(dialect, statements), "categories", {"search": "kitchen"}, {"role": "admin"})
    return statements[0]


async def test_postgres_search_uses_ilike():
    sql = await _search_sql(PostgresDialect())
    assert '"name"::text ILIKE $1' in sql
    assert '"description"::text ILIKE $2' in sql


async def test_mysql_search_compares_lowercase():
    sql = await _search_sql(MySQLDialect())
    assert "LOWER(`name`) LIKE LOWER(%s)" in sql
    assert "LOWER(`description`) LIKE LOWER(%s)" in sql

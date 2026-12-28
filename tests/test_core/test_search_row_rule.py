# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A search by a role whose access entry has a row condition numbered the condition's
placeholder from 0, like the search terms, so with numbered placeholders (PostgreSQL $1) both
were the first one: `"title" ILIKE $1 ... AND ("user_id" = $1)` with params
('%term%', 5, limit). MySQL's positional %s was not affected."""
import logging
import re
from contextlib import asynccontextmanager
from types import SimpleNamespace

from kirak.core.database.dialects.mysql import MySQLDialect
from kirak.core.database.dialects.postgres import PostgresDialect
from kirak.core.operations.search import _search

MODEL = {
    "table": "posts",
    "schema": {
        "title": {"type": "string", "searchable": True},
        "body": {"type": "text", "searchable": True},
        "user_id": {"type": "integer"},
    },
    "access": {"search": [{"role": "user", "condition": "user_id = {user_id}"}, {"role": "admin"}]},
}
USER = {"role": "user", "user_id": 5}


class _RecordingCursor:
    def __init__(self, calls):
        self.calls = calls

    async def execute(self, sql, params=None):
        self.calls.append((sql, tuple(params or ())))

    async def fetchall(self):
        return []


def _kirak(dialect, calls):
    @asynccontextmanager
    async def cursor():
        yield _RecordingCursor(calls)

    @asynccontextmanager
    async def acquire():
        yield SimpleNamespace(cursor=cursor)

    db = SimpleNamespace(dialect=dialect, acquire=acquire)
    return SimpleNamespace(models={"posts": MODEL}, db=db, logger=logging.getLogger("test"),
                           manifest=SimpleNamespace(cache=None))


async def _search_call(dialect, where=None, **options):
    calls = []
    await _search(_kirak(dialect, calls), "posts", {"where": where or {}, "search": "kitchen", **options}, USER)
    return calls[0]


async def test_postgres_numbers_the_row_condition_after_the_search_terms():
    sql, params = await _search_call(PostgresDialect())
    assert '"title"::text ILIKE $1' in sql and '"body"::text ILIKE $2' in sql
    assert '"user_id" = $3' in sql
    assert params[:3] == ("%kitchen%", "%kitchen%", 5)


async def test_every_placeholder_names_its_own_value():
    sql, params = await _search_call(PostgresDialect(), {"title__ne": "x"}, limit=5)
    numbers = sorted({int(n) for n in re.findall(r"\$(\d+)", sql)})
    assert numbers == list(range(1, len(params) + 1))


async def test_mysql_is_unchanged():
    sql, params = await _search_call(MySQLDialect())
    assert sql.count("%s") == len(params)
    assert params[:3] == ("%kitchen%", "%kitchen%", 5)

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The statements an update sends: the updated ids come from RETURNING, or on
MySQL from a read before the write with the same WHERE; an update by id and a bulk update whose
every id was changed read nothing back. A unique field costs no read before a create or an
update: the database's UNIQUE constraint checks it. An upsert is one statement on
PostgreSQL and SQLite, and on MySQL one more read only for a row rule."""
import logging

import pytest
from contextlib import asynccontextmanager
from types import SimpleNamespace

from kirak.core.database.dialects.mysql import MySQLDialect
from kirak.core.database.dialects.postgres import PostgresDialect
from kirak.core.operations.create import _create
from kirak.core.exceptions import PermissionDenied
from kirak.core.operations.update import _update
from kirak.core.operations.upsert import _upsert

MODEL = {
    "table": "notes", "id_type": "integer",
    "schema": {"owner_id": {"type": "integer"}, "title": {"type": "string"}},
    "access": {"update": [{"role": "user", "condition": "owner_id = {user_id}"}]},
}
OPEN_MODEL = {**MODEL, "access": {"update": [{"role": "user"}]}}
_RULE = [{"role": "user", "condition": "owner_id = {user_id}"}]
UPSERT_MODEL = {"table": "notes", "id_type": "integer", "schema": {"slug": {"type": "string", "unique": True},
                                             "owner_id": {"type": "integer"}, "title": {"type": "string"}},
                "access": {"create": _RULE, "upsert": _RULE}}
OPEN_UPSERT_MODEL = {**UPSERT_MODEL, "access": {"create": [{"role": "user"}], "upsert": [{"role": "user"}]}}
UNIQUE_MODEL = {"table": "notes", "id_type": "integer", "schema": {"title": {"type": "string", "unique": True}},
                "access": {"create": [{"role": "user"}], "update": [{"role": "user"}]}}
USER = {"role": "user", "user_id": 7, "id": 7}


class _Cursor:
    def __init__(self, log, rows, rowcount):
        self.log, self.rows, self.rowcount = log, rows, rowcount

    async def execute(self, sql, params=None):
        self.log.append((sql, params))

    async def fetchall(self):
        return self.rows

    async def fetchone(self):
        return self.rows[0] if self.rows else None

    lastrowid = 9


def _kirak(dialect, log, rows=(), rowcount=1, model=MODEL):
    @asynccontextmanager
    async def cursor():
        yield _Cursor(log, list(rows), rowcount)

    @asynccontextmanager
    async def transaction():
        yield

    conn = SimpleNamespace(cursor=cursor, transaction=transaction)

    @asynccontextmanager
    async def acquire():
        yield conn

    db = SimpleNamespace(dialect=dialect, acquire=acquire)
    return SimpleNamespace(models={"notes": model}, db=db, logger=logging.getLogger("test"),
                           manifest=SimpleNamespace(cache=None))


async def test_postgres_returns_the_ids_from_the_update():
    log = []
    result = await _update(_kirak(PostgresDialect(), log, rows=[{"id": 3}]), "notes",
                           {"data": {"title": "z"}, "where": {"title": "a"}}, USER)
    [(sql, _)] = log
    assert sql.startswith('UPDATE "notes"') and sql.endswith("RETURNING id")
    assert "owner_id" in sql  # the row rule is part of the WHERE that selects the ids
    assert result["data"]["id"] == 3


async def test_mysql_reads_the_ids_first_with_the_row_rule():
    log = []
    result = await _update(_kirak(MySQLDialect(), log, rows=[{"id": 3}]), "notes",
                           {"data": {"title": "z"}, "where": {"title": "a"}}, USER)
    (select, select_params), (update, update_params) = log
    assert select.startswith("SELECT id FROM `notes` WHERE") and select.endswith("FOR UPDATE")
    assert "owner_id" in select
    assert update.startswith("UPDATE `notes`")
    assert tuple(update_params[-len(select_params):]) == tuple(select_params)
    assert result["data"]["id"] == 3


async def test_mysql_update_by_id_reads_nothing():
    log = []
    result = await _update(_kirak(MySQLDialect(), log), "notes",
                           {"data": {"title": "z"}, "where": {"id": "5"}}, USER)
    assert len(log) == 1 and log[0][0].startswith("UPDATE")
    assert result["data"] == {"updated_count": 1, "id": 5}


async def test_postgres_bulk_update_returns_ids():
    log = []
    kirak = _kirak(PostgresDialect(), log, rows=[{"id": 1}, {"id": 2}], rowcount=2, model=OPEN_MODEL)
    result = await _update(kirak, "notes", {"data": [{"id": 1, "title": "a"}, {"id": "2", "title": "b"}]}, USER)
    [(sql, _)] = log
    assert sql.endswith("RETURNING id")
    assert result["data"]["updated_ids"] == [1, 2] and result["data"]["failed_count"] == 0


async def test_mysql_bulk_update_reads_nothing_when_every_id_changed():
    log = []
    kirak = _kirak(MySQLDialect(), log, rowcount=2, model=OPEN_MODEL)
    result = await _update(kirak, "notes", {"data": [{"id": 1, "title": "a"}, {"id": "2", "title": "b"}]}, USER)
    assert len(log) == 1 and log[0][0].startswith("UPDATE")
    assert result["data"]["updated_ids"] == [1, 2] and result["data"]["failed_count"] == 0


async def test_mysql_bulk_update_reads_the_ids_when_fewer_changed():
    log = []
    kirak = _kirak(MySQLDialect(), log, rows=[{"id": 1}], rowcount=1, model=OPEN_MODEL)
    result = await _update(kirak, "notes", {"data": [{"id": 1, "title": "a"}, {"id": 2, "title": "b"}]}, USER)
    assert [sql.split()[0] for sql, _ in log] == ["UPDATE", "SELECT"]
    assert result["data"]["updated_ids"] == [1]
    assert [f["record"]["id"] for f in result["data"]["failed_records"]] == [2]


async def test_create_with_a_unique_field_sends_only_the_insert():
    for dialect in (PostgresDialect(), MySQLDialect()):
        log = []
        await _create(_kirak(dialect, log, rows=[{"id": 9}], model=UNIQUE_MODEL), "notes", {"data": {"title": "a"}}, USER)
        assert [sql.split()[0] for sql, _ in log] == ["INSERT"]


async def test_update_of_a_unique_field_sends_only_the_update():
    log = []
    await _update(_kirak(MySQLDialect(), log, model=UNIQUE_MODEL), "notes",
                  {"data": {"title": "a"}, "where": {"id": 9}}, USER)
    assert [sql.split()[0] for sql, _ in log] == ["UPDATE"]


async def _upsert_log(dialect, model, rows):
    log = []
    result = await _upsert(_kirak(dialect, log, rows=rows, model=model), "notes",
                           {"where": {"slug": "s"}, "data": {"title": "t"}}, USER)
    return log, result


@pytest.mark.parametrize("model", [UPSERT_MODEL, OPEN_UPSERT_MODEL], ids=["row rule", "no rule"])
async def test_postgres_upsert_is_one_statement(model):
    log, result = await _upsert_log(PostgresDialect(), model, [{"id": 4}])
    [(sql, _)] = log
    assert "ON CONFLICT" in sql and sql.endswith("RETURNING id")
    assert ("WHERE EXISTS" in sql) == (model is UPSERT_MODEL)
    assert result["data"]["id"] == 4


async def test_postgres_upsert_onto_a_row_the_rule_refuses_is_403():
    with pytest.raises(PermissionDenied):
        await _upsert_log(PostgresDialect(), UPSERT_MODEL, [])


async def test_mysql_upsert_with_a_row_rule_reads_once_then_writes():
    log, result = await _upsert_log(MySQLDialect(), UPSERT_MODEL, [{"allowed": 1}])
    (check, _), (upsert, _) = log
    assert check.startswith("SELECT CASE WHEN")
    assert "ON DUPLICATE KEY UPDATE `id` = LAST_INSERT_ID(`id`)" in upsert
    assert result["data"]["id"] == 9  # the cursor's lastrowid


async def test_mysql_upsert_without_a_row_rule_is_one_statement():
    log, _ = await _upsert_log(MySQLDialect(), OPEN_UPSERT_MODEL, [])
    assert [sql.split()[0] for sql, _ in log] == ["INSERT"]


async def test_mysql_upsert_onto_a_row_the_rule_refuses_is_403():
    with pytest.raises(PermissionDenied):
        await _upsert_log(MySQLDialect(), UPSERT_MODEL, [{"allowed": 0}])

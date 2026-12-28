# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The ids an update reports, on live MySQL, PostgreSQL and SQLite.

An update reported the ids of the rows matching the caller's filter after the write: without
the row rule (other users' rows), and missing the updated rows when the update changed a
filtered field. Bulk update re-read every batch's ids.

Requires KIRAK_INTEGRATION=1 and tests/docker-compose.yml; skipped otherwise.
"""
from __future__ import annotations

import os

import pytest
import pytest_asyncio

from kirak.core.exceptions import ValidationError
from kirak.core.operations.update import _update
from tests.db_engines import ENGINES, connect_config, placeholders

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

_OWNER, _OTHER = 7, 8
_USER = {"id": _OWNER, "user_id": _OWNER, "role": "user", "token": None}
_SCHEMA = {"owner_id": {"type": "integer"}, "title": {"type": "string"}}
MODELS = {
    "upd_owned": {"table": "upd_owned", "id_type": "integer", "schema": _SCHEMA,
                  "access": {"update": [{"role": "user", "condition": "owner_id = {user_id}"}]}},
    "upd_open": {"table": "upd_open", "id_type": "integer", "schema": _SCHEMA, "access": {"update": [{"role": "user"}]}},
}
_ID = {"mysql": "INT AUTO_INCREMENT PRIMARY KEY", "postgres": "SERIAL PRIMARY KEY",
       "sqlite": "INTEGER PRIMARY KEY AUTOINCREMENT"}
_SEED = [(_OWNER, "a"), (_OWNER, "shared"), (_OTHER, "shared"), (_OTHER, "b")]


async def _sql(db, statement, params=()):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement, params)
            return await cur.fetchall() if statement.lstrip().upper().startswith("SELECT") else None


@pytest_asyncio.fixture(params=ENGINES)
async def app(request, tmp_path_factory):
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine

    engine = request.param
    db = create_database_driver(engine, connect_config(engine, tmp_path_factory))
    await db.connect()
    ph = placeholders(engine, 2)
    for table in MODELS:
        await _sql(db, f"DROP TABLE IF EXISTS {table}")
        await _sql(db, f"CREATE TABLE {table} (id {_ID[engine]}, owner_id INTEGER NOT NULL, "
                       f"title VARCHAR(255), updated_at TIMESTAMP NULL)")
        for owner, title in _SEED:
            await _sql(db, f"INSERT INTO {table} (owner_id, title) VALUES ({ph})", (owner, title))
    yield CrudEngine(models=MODELS, db_pool=db, auth=None), db
    for table in MODELS:
        await _sql(db, f"DROP TABLE IF EXISTS {table}")
    await db.disconnect()


async def _rows(db, table):
    return {r["id"]: (r["owner_id"], r["title"]) for r in await _sql(db, f"SELECT id, owner_id, title FROM {table}")}


async def _id(db, table, owner, title):
    return next(i for i, row in (await _rows(db, table)).items() if row == (owner, title))


async def test_reports_only_the_rows_the_row_rule_lets_it_change(app):
    engine, db = app
    mine = await _id(db, "upd_owned", _OWNER, "shared")
    result = await _update(engine, "upd_owned", {"data": {"title": "edited"}, "where": {"title": "shared"}}, _USER)
    assert result["data"] == {"updated_count": 1, "id": mine}
    assert (await _rows(db, "upd_owned"))[await _id(db, "upd_owned", _OTHER, "shared")] == (_OTHER, "shared")


async def test_reports_the_rows_whose_filtered_field_it_changed(app):
    engine, db = app
    row = await _id(db, "upd_owned", _OWNER, "a")
    result = await _update(engine, "upd_owned", {"data": {"title": "z"}, "where": {"title": "a"}}, _USER)
    assert result["data"] == {"updated_count": 1, "id": row}


async def test_several_rows_are_reported_as_a_list(app):
    engine, db = app
    result = await _update(engine, "upd_open", {"data": {"title": "all"}, "where": {"title": "shared"}}, _USER)
    assert result["data"]["updated_count"] == 2
    assert sorted(result["data"]["id"]) == sorted(
        [await _id(db, "upd_open", _OWNER, "all"), await _id(db, "upd_open", _OTHER, "all")])


async def test_by_id(app):
    engine, db = app
    row = await _id(db, "upd_owned", _OWNER, "a")
    result = await _update(engine, "upd_owned", {"data": {"title": "z"}, "where": {"id": str(row)}}, _USER)
    assert result["data"] == {"updated_count": 1, "id": row}
    theirs = await _id(db, "upd_owned", _OTHER, "b")
    result = await _update(engine, "upd_owned", {"data": {"title": "z"}, "where": {"id": theirs}}, _USER)
    assert result["data"] == {"updated_count": 0, "id": []}
    assert (await _rows(db, "upd_owned"))[theirs] == (_OTHER, "b")


async def test_bulk_update_reports_updated_and_missing_ids(app):
    engine, db = app
    a, b = await _id(db, "upd_open", _OWNER, "a"), await _id(db, "upd_open", _OTHER, "b")
    result = await _update(engine, "upd_open", {"data": [
        {"id": a, "title": "a2"}, {"id": str(b), "title": "b2"}, {"id": 999, "title": "none"}]}, _USER)
    data = result["data"]
    assert sorted(data["updated_ids"]) == sorted([a, b])
    assert [f["record"]["id"] for f in data["failed_records"]] == [999]
    rows = await _rows(db, "upd_open")
    assert rows[a] == (_OWNER, "a2") and rows[b] == (_OTHER, "b2")


async def test_bulk_update_of_only_missing_ids_is_refused(app):
    engine, _ = app
    with pytest.raises(ValidationError):
        await _update(engine, "upd_open", {"data": [{"id": 998, "title": "x"}, {"id": 999, "title": "y"}]}, _USER)

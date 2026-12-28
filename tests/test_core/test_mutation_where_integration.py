# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Against live MySQL, Postgres and SQLite: GraphQL delete / destroy with where remove only the
rows the where names, never every row the caller owns.

Requires KIRAK_INTEGRATION=1 and tests/docker-compose.yml running.
"""
from __future__ import annotations

import os

import pytest
import pytest_asyncio

from kirak.core.context import set_user_context
from kirak.core.exceptions import KirakException
from tests.db_engines import ENGINES, connect_config, placeholders

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

_OWNER, _OTHER = 7, 8
_USER = {"id": _OWNER, "user_id": _OWNER, "role": "user", "token": "user-token", "status_code": 200}
_ACCESS = {op: [{"role": "user", "condition": "owner_id = {user_id}"}]
           for op in ("fetch", "search", "update", "delete", "destroy", "restore")}
_SCHEMA = {"owner_id": {"type": "integer"}, "title": {"type": "string"}}
MODELS = {
    "lt21_notes": {"table": "lt21_notes", "id_type": "integer", "soft_delete": True, "schema": _SCHEMA, "access": _ACCESS},
    "lt21_hard": {"table": "lt21_hard", "id_type": "integer", "schema": _SCHEMA, "access": _ACCESS},
}

_DDL = {
    "mysql": [
        "DROP TABLE IF EXISTS lt21_notes", "DROP TABLE IF EXISTS lt21_hard",
        """CREATE TABLE lt21_notes (id INT AUTO_INCREMENT PRIMARY KEY, owner_id INT NOT NULL,
           title VARCHAR(255), created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
           updated_at DATETIME DEFAULT CURRENT_TIMESTAMP, deleted_at DATETIME DEFAULT NULL)""",
        """CREATE TABLE lt21_hard (id INT AUTO_INCREMENT PRIMARY KEY, owner_id INT NOT NULL,
           title VARCHAR(255), created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
           updated_at DATETIME DEFAULT CURRENT_TIMESTAMP)""",
    ],
    "postgres": [
        "DROP TABLE IF EXISTS lt21_notes", "DROP TABLE IF EXISTS lt21_hard",
        """CREATE TABLE lt21_notes (id SERIAL PRIMARY KEY, owner_id INTEGER NOT NULL,
           title VARCHAR(255), created_at TIMESTAMP DEFAULT NOW(), updated_at TIMESTAMP DEFAULT NOW(),
           deleted_at TIMESTAMP DEFAULT NULL)""",
        """CREATE TABLE lt21_hard (id SERIAL PRIMARY KEY, owner_id INTEGER NOT NULL,
           title VARCHAR(255), created_at TIMESTAMP DEFAULT NOW(), updated_at TIMESTAMP DEFAULT NOW())""",
    ],
    "sqlite": [
        "DROP TABLE IF EXISTS lt21_notes", "DROP TABLE IF EXISTS lt21_hard",
        """CREATE TABLE lt21_notes (id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL,
           title VARCHAR(255), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
           deleted_at TIMESTAMP DEFAULT NULL)""",
        """CREATE TABLE lt21_hard (id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL,
           title VARCHAR(255), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""",
    ],
}
_SEED = [(_OWNER, "a"), (_OWNER, "b"), (_OWNER, "c"), (_OTHER, "theirs")]


async def _sql(db, statement, params=()):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement, params)
            return await cur.fetchall() if statement.lstrip().upper().startswith("SELECT") else None


@pytest_asyncio.fixture(params=ENGINES)
async def app(request, tmp_path_factory):
    """(engine, db, ids of the owner's three rows) per table, on fresh tables."""
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine
    from kirak.core.manifest import KirakManifest

    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory))
    await db.connect()
    for statement in _DDL[request.param]:
        await _sql(db, statement)
    ph = placeholders(request.param, 2)
    for table in ("lt21_notes", "lt21_hard"):
        for owner, title in _SEED:
            await _sql(db, f"INSERT INTO {table} (owner_id, title) VALUES ({ph})", (owner, title))
    engine = CrudEngine(models=MODELS, db_pool=db, auth=None, manifest=KirakManifest())
    yield engine, db
    for statement in _DDL[request.param][:2]:
        await _sql(db, statement)
    await db.disconnect()


async def _graphql(engine, query):
    set_user_context(_USER)
    try:
        return 200, await engine.graphql({"query": query})
    except KirakException as exc:
        return exc.status_code, None


async def _titles_left(db, table):
    where = " WHERE deleted_at IS NULL" if table == "lt21_notes" else ""
    rows = await _sql(db, f"SELECT title FROM {table}{where} ORDER BY id")
    return [r["title"] for r in rows]


async def _id_of(db, table, title):
    rows = await _sql(db, f"SELECT id, title FROM {table} ORDER BY id")
    return next(r["id"] for r in rows if r["title"] == title)


@pytest.mark.asyncio
@pytest.mark.parametrize("table,mutation", [("lt21_notes", "deleteLt21Notes"), ("lt21_hard", "destroyLt21Hard")])
async def test_where_removes_only_the_named_row(app, table, mutation):
    engine, db = app
    row = await _id_of(db, table, "b")
    status, _ = await _graphql(engine, f"mutation {{ {mutation}(where: {{id: {row}}}) }}")
    assert status == 200
    assert await _titles_left(db, table) == ["a", "c", "theirs"]


@pytest.mark.asyncio
@pytest.mark.parametrize("table,mutation", [("lt21_notes", "deleteLt21Notes"), ("lt21_hard", "destroyLt21Hard")])
async def test_where_with_operator(app, table, mutation):
    engine, db = app
    rows = [await _id_of(db, table, t) for t in ("a", "c")]
    status, _ = await _graphql(engine, f"mutation {{ {mutation}(where: {{id: {{in: {rows}}}}}) }}")
    assert status == 200
    assert await _titles_left(db, table) == ["b", "theirs"]


@pytest.mark.asyncio
@pytest.mark.parametrize("table,mutation", [("lt21_notes", "deleteLt21Notes"), ("lt21_hard", "destroyLt21Hard")])
async def test_ids_with_row_condition(app, table, mutation):
    """MySQL bound the ids and the row condition's value in swapped order: nothing was deleted."""
    engine, db = app
    row = await _id_of(db, table, "b")
    status, _ = await _graphql(engine, f"mutation {{ {mutation}(ids: [{row}]) }}")
    assert status == 200
    assert await _titles_left(db, table) == ["a", "c", "theirs"]


@pytest.mark.asyncio
@pytest.mark.parametrize("table,mutation", [("lt21_notes", "deleteLt21Notes"), ("lt21_hard", "destroyLt21Hard")])
async def test_another_users_row_is_untouched(app, table, mutation):
    engine, db = app
    row = await _id_of(db, table, "theirs")
    status, _ = await _graphql(engine, f"mutation {{ {mutation}(where: {{id: {row}}}) }}")
    assert status == 200
    assert await _titles_left(db, table) == ["a", "b", "c", "theirs"]


@pytest.mark.asyncio
@pytest.mark.parametrize("table,mutation", [("lt21_notes", "deleteLt21Notes"), ("lt21_hard", "destroyLt21Hard")])
async def test_unknown_where_field_is_refused(app, table, mutation):
    engine, db = app
    status, _ = await _graphql(engine, f'mutation {{ {mutation}(where: {{bogus: "x"}}) }}')
    assert status == 400
    assert await _titles_left(db, table) == ["a", "b", "c", "theirs"]


@pytest.mark.asyncio
async def test_update_where_with_operator(app):
    engine, db = app
    row = await _id_of(db, "lt21_notes", "b")
    status, _ = await _graphql(engine, f'mutation {{ updateLt21Notes(where: {{id: {{gte: {row}}}}}, input: {{title: "z"}}) }}')
    assert status == 200
    assert await _titles_left(db, "lt21_notes") == ["a", "z", "z", "theirs"]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,table", [("delete", "lt21_notes"), ("destroy", "lt21_hard")])
async def test_rest_unknown_filter_does_not_fall_back_to_the_row_condition(app, operation, table):
    engine, db = app
    set_user_context(_USER)
    with pytest.raises(KirakException) as exc:
        await getattr(engine, operation)(table, {"bogus": "x"})
    assert exc.value.status_code == 400
    assert await _titles_left(db, table) == ["a", "b", "c", "theirs"]

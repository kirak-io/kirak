# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Against live MySQL, Postgres and SQLite: a write may not move a row out of the caller's rows.
The row rule (owner_id = {user_id}) selects the rows an update touches; the new values must
satisfy it too, as create already enforces.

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
_ADMIN = {"id": 1, "user_id": 1, "role": "admin", "token": "admin-token", "status_code": 200}
_OWN = [{"role": "user", "condition": "owner_id = {user_id}"}, {"role": "admin"}]
MODELS = {
    "lt25_notes": {
        "table": "lt25_notes", "id_type": "integer", "soft_delete": True,
        "schema": {"owner_id": {"type": "integer"}, "slug": {"type": "string", "unique": True},
                   "title": {"type": "string"}},
        "access": {op: _OWN for op in ("create", "fetch", "search", "update", "upsert", "delete", "restore")},
    },
}
_DDL = {
    "mysql": [
        "DROP TABLE IF EXISTS lt25_notes",
        """CREATE TABLE lt25_notes (id INT AUTO_INCREMENT PRIMARY KEY, owner_id INT NOT NULL,
           slug VARCHAR(100) NOT NULL UNIQUE, title VARCHAR(255),
           created_at DATETIME DEFAULT CURRENT_TIMESTAMP, updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
           deleted_at DATETIME DEFAULT NULL)""",
    ],
    "postgres": [
        "DROP TABLE IF EXISTS lt25_notes",
        """CREATE TABLE lt25_notes (id SERIAL PRIMARY KEY, owner_id INTEGER NOT NULL,
           slug VARCHAR(100) NOT NULL UNIQUE, title VARCHAR(255),
           created_at TIMESTAMP DEFAULT NOW(), updated_at TIMESTAMP DEFAULT NOW(),
           deleted_at TIMESTAMP DEFAULT NULL)""",
    ],
    "sqlite": [
        "DROP TABLE IF EXISTS lt25_notes",
        """CREATE TABLE lt25_notes (id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL,
           slug VARCHAR(100) NOT NULL UNIQUE, title VARCHAR(255),
           created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
           deleted_at TIMESTAMP DEFAULT NULL)""",
    ],
}


async def _sql(db, statement, params=()):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement, params)
            return await cur.fetchall() if statement.lstrip().upper().startswith("SELECT") else None


@pytest_asyncio.fixture(params=ENGINES)
async def app(request, tmp_path_factory):
    """(engine, db, id of the owner's row 'mine'), on a fresh table."""
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine

    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory))
    await db.connect()
    for statement in _DDL[request.param]:
        await _sql(db, statement)
    ph = placeholders(request.param, 3)
    for owner, slug in ((_OWNER, "mine"), (_OTHER, "theirs")):
        await _sql(db, f"INSERT INTO lt25_notes (owner_id, slug, title) VALUES ({ph})", (owner, slug, slug))
    rows = await _sql(db, "SELECT id FROM lt25_notes WHERE slug = 'mine'")
    yield CrudEngine(models=MODELS, db_pool=db, auth=None), db, rows[0]["id"]
    await _sql(db, _DDL[request.param][0])
    await db.disconnect()


async def _owners(db):
    rows = await _sql(db, "SELECT slug, owner_id FROM lt25_notes ORDER BY slug")
    return {r["slug"]: r["owner_id"] for r in rows}


async def _call(user, operation, *args):
    set_user_context(user)
    try:
        await operation(*args)
        return 200
    except KirakException as exc:
        return exc.status_code


@pytest.mark.asyncio
async def test_update_cannot_give_the_row_to_another_user(app):
    engine, db, mine = app
    status = await _call(_USER, engine.update, "lt25_notes", {"id": mine}, {"owner_id": _OTHER})
    assert status == 403
    assert await _owners(db) == {"mine": _OWNER, "theirs": _OTHER}


@pytest.mark.asyncio
async def test_update_may_keep_its_own_owner_and_change_other_fields(app):
    engine, db, mine = app
    status = await _call(_USER, engine.update, "lt25_notes",
                         {"id": mine}, {"owner_id": _OWNER, "title": "renamed"})
    assert status == 200
    rows = await _sql(db, "SELECT title FROM lt25_notes WHERE slug = 'mine'")
    assert rows[0]["title"] == "renamed"


@pytest.mark.asyncio
async def test_graphql_update_cannot_give_the_row_away(app):
    engine, db, mine = app
    query = f"mutation {{ updateLt25Notes(where: {{id: {mine}}}, input: {{owner_id: {_OTHER}}}) }}"
    status = await _call(_USER, engine.graphql, {"query": query})
    assert status == 403
    assert await _owners(db) == {"mine": _OWNER, "theirs": _OTHER}


@pytest.mark.asyncio
async def test_restore_cannot_give_the_row_away(app):
    engine, db, mine = app
    assert await _call(_USER, engine.delete, "lt25_notes", {"id": mine}) == 200
    status = await _call(_USER, engine.restore, "lt25_notes", {"id": mine}, {"owner_id": _OTHER})
    assert status == 403
    assert await _owners(db) == {"mine": _OWNER, "theirs": _OTHER}


@pytest.mark.asyncio
async def test_upsert_cannot_give_the_row_away(app):
    engine, db, _ = app
    status = await _call(_USER, engine.upsert, "lt25_notes",
                         {"slug": "mine"}, {"owner_id": _OTHER, "title": "x"})
    assert status == 403
    assert await _owners(db) == {"mine": _OWNER, "theirs": _OTHER}


@pytest.mark.asyncio
async def test_admin_without_a_row_rule_may_change_the_owner(app):
    engine, db, mine = app
    status = await _call(_ADMIN, engine.update, "lt25_notes", {"id": mine}, {"owner_id": _OTHER})
    assert status == 200
    assert await _owners(db) == {"mine": _OTHER, "theirs": _OTHER}

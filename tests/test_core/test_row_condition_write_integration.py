# SPDX-License-Identifier: Apache-2.0
"""The values a write leaves must satisfy the role's row condition, whatever its
shape. Only a simple equality (owner_id = {user_id}) was enforced; with AND / OR a user
could create a row for another account or hand one over. The database now checks the new
values before the write, so a refused write changes nothing and uses no id.

Requires ``KIRAK_INTEGRATION=1`` and live MySQL + Postgres (``tests/docker-compose.yml``); SQLite is a temporary file.
"""
from __future__ import annotations

import os

import pytest
import pytest_asyncio

from kirak.cli.ddl import generate_create_table
from kirak.core.context import set_user_context
from kirak.core.database.factory import create_database_driver
from kirak.core.engine import CrudEngine
from kirak.core.exceptions import KirakException
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

_ME, _OTHER, _THIRD = 7, 8, 9
_USER = {"id": _ME, "user_id": _ME, "role": "user", "token": None}
_ADMIN = {"id": 1, "user_id": 1, "role": "admin", "token": None}
_EITHER = [{"role": "user", "condition": "owner_id = {user_id} OR assignee_id = {user_id}"}, {"role": "admin"}]
_OPEN_DRAFT = [{"role": "user", "condition": "owner_id = {user_id} AND status < 2"}, {"role": "admin"}]
MODELS = {
    "lt192_tasks": {
        "table": "lt192_tasks", "id_type": "integer", "soft_delete": True,
        "schema": {"slug": {"type": "string", "unique": True}, "owner_id": {"type": "integer"},
                   "assignee_id": {"type": "integer"}, "title": {"type": "string"}},
        "access": {op: _EITHER for op in ("create", "fetch", "update", "upsert", "delete", "restore")},
    },
    "lt192_drafts": {
        "table": "lt192_drafts", "id_type": "integer",
        "schema": {"owner_id": {"type": "integer"}, "status": {"type": "integer", "default": 0},
                   "title": {"type": "string"}},
        "access": {op: _OPEN_DRAFT for op in ("create", "fetch", "update")},
    },
}
_TASKS = [("mine", _ME, None), ("shared", _ME, _ME), ("theirs", _OTHER, None)]


@pytest_asyncio.fixture(params=ENGINES)
async def app(request, tmp_path_factory):
    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory))
    await db.connect()
    drops = [f"DROP TABLE IF EXISTS {name}" for name in MODELS]
    await _sql(db, *drops, *(generate_create_table(name, config, request.param) for name, config in MODELS.items()))
    crud = CrudEngine(models=MODELS, db_pool=db, auth=None)
    set_user_context(_ADMIN)
    for slug, owner, assignee in _TASKS:
        await crud.create("lt192_tasks", {"slug": slug, "owner_id": owner, "assignee_id": assignee})
    await crud.create("lt192_drafts", {"owner_id": _ME, "title": "draft"})
    try:
        yield crud, db
    finally:
        await _sql(db, *drops)
        await db.disconnect()


async def _sql(db, *statements):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            for statement in statements:
                await cur.execute(statement)
            return await cur.fetchall() if statements[-1].lstrip().upper().startswith("SELECT") else None


async def _call(user, operation, *args):
    set_user_context(user)
    try:
        return 200, await operation(*args)
    except KirakException as exc:
        return exc.status_code, None


async def _tasks(db):
    rows = await _sql(db, "SELECT slug, owner_id, deleted_at FROM lt192_tasks ORDER BY slug")
    return {r["slug"]: r["owner_id"] for r in rows}


async def _id_of(db, table, column, value):
    rows = await _sql(db, f"SELECT id FROM {table} WHERE {column} = '{value}'")
    return rows[0]["id"]


@pytest.mark.parametrize("data", [
    {"owner_id": _OTHER, "assignee_id": _THIRD},  # neither is the caller
    {"title": "no owner"},                          # both NULL: the condition is not true
])
async def test_create_outside_the_rule_is_refused(app, data):
    engine, db = app
    status, _ = await _call(_USER, engine.create, "lt192_tasks", {"slug": "new", **data})
    assert status == 403
    assert "new" not in await _tasks(db)


@pytest.mark.parametrize("data", [{"owner_id": _ME}, {"owner_id": _OTHER, "assignee_id": _ME}])
async def test_create_inside_the_rule_is_allowed(app, data):
    engine, db = app
    status, _ = await _call(_USER, engine.create, "lt192_tasks", {"slug": "new", **data})
    assert status == 200
    assert "new" in await _tasks(db)


async def test_a_refused_create_uses_no_id(app):
    engine, db = app
    last = await _id_of(db, "lt192_tasks", "slug", "theirs")
    refused, _ = await _call(_USER, engine.create, "lt192_tasks",
                             {"slug": "x", "owner_id": _OTHER, "assignee_id": _THIRD})
    allowed, _ = await _call(_USER, engine.create, "lt192_tasks", {"slug": "y", "owner_id": _ME})
    assert (refused, allowed) == (403, 200)
    assert await _id_of(db, "lt192_tasks", "slug", "y") == last + 1


async def test_update_cannot_give_the_row_away(app):
    engine, db = app
    mine = await _id_of(db, "lt192_tasks", "slug", "mine")
    status, _ = await _call(_USER, engine.update, "lt192_tasks", {"id": mine}, {"owner_id": _OTHER})
    assert status == 403
    assert (await _tasks(db))["mine"] == _ME


async def test_update_may_change_the_owner_while_still_assigned(app):
    engine, db = app
    shared = await _id_of(db, "lt192_tasks", "slug", "shared")
    status, _ = await _call(_USER, engine.update, "lt192_tasks",
                            {"id": shared}, {"owner_id": _OTHER})
    assert status == 200
    assert (await _tasks(db))["shared"] == _OTHER


async def test_update_of_other_fields_is_allowed(app):
    engine, db = app
    status, result = await _call(_USER, engine.update, "lt192_tasks",
                                 {"slug": "mine"}, {"title": "renamed"})
    assert status == 200 and result["data"]["updated_count"] == 1


async def test_graphql_update_cannot_give_the_row_away(app):
    engine, db = app
    mine = await _id_of(db, "lt192_tasks", "slug", "mine")
    query = f"mutation {{ updateLt192Tasks(where: {{id: {mine}}}, input: {{owner_id: {_OTHER}}}) }}"
    status, _ = await _call(_USER, engine.graphql, {"query": query})
    assert status == 403
    assert (await _tasks(db))["mine"] == _ME


async def test_restore_cannot_give_the_row_away(app):
    engine, db = app
    mine = await _id_of(db, "lt192_tasks", "slug", "mine")
    assert (await _call(_USER, engine.delete, "lt192_tasks", {"id": mine}))[0] == 200
    status, _ = await _call(_USER, engine.restore, "lt192_tasks",
                            {"id": mine}, {"owner_id": _OTHER})
    assert status == 403
    assert (await _tasks(db))["mine"] == _ME


@pytest.mark.parametrize("data, expected", [
    ({"slug": "mine", "owner_id": _OTHER}, 403),                       # update case: gives it away
    ({"slug": "new", "owner_id": _OTHER, "assignee_id": _THIRD}, 403),  # insert case: not the caller's
    ({"slug": "new", "owner_id": _ME}, 200),
])
async def test_upsert_is_checked_in_both_cases(app, data, expected):
    engine, db = app
    before = await _tasks(db)
    status, _ = await _call(_USER, engine.upsert, "lt192_tasks", {"slug": data["slug"]},
                            {k: v for k, v in data.items() if k != "slug"})
    assert status == expected
    if expected == 403:
        assert await _tasks(db) == before


async def test_admin_without_a_row_rule_may_set_any_owner(app):
    engine, db = app
    mine = await _id_of(db, "lt192_tasks", "slug", "mine")
    status, _ = await _call(_ADMIN, engine.update, "lt192_tasks", {"id": mine}, {"owner_id": _OTHER})
    assert status == 200


@pytest.mark.parametrize("data, expected", [
    ({"owner_id": _ME, "status": 5}, 403),
    ({"owner_id": _OTHER}, 403),
    ({"owner_id": _ME}, 200),  # status takes its default, 0
])
async def test_an_and_rule_checks_every_part_on_create(app, data, expected):
    engine, _ = app
    status, _ = await _call(_USER, engine.create, "lt192_drafts", {"title": "t", **data})
    assert status == expected


async def test_an_and_rule_checks_every_part_on_update(app):
    engine, db = app
    draft = await _id_of(db, "lt192_drafts", "title", "draft")
    status, _ = await _call(_USER, engine.update, "lt192_drafts", {"id": draft}, {"status": 5})
    assert status == 403
    rows = await _sql(db, "SELECT status FROM lt192_drafts")
    assert rows[0]["status"] == 0

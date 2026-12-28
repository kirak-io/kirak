# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Upsert on live MySQL, PostgreSQL and SQLite: the row rule and the id are settled in
the upsert itself (PostgreSQL, SQLite) or with one read before it (MySQL, only with a row rule),
and the id comes back for an insert, an update and an update that changes nothing.

Requires KIRAK_INTEGRATION=1 and tests/docker-compose.yml; skipped otherwise.
"""
from __future__ import annotations

import os

import pytest
import pytest_asyncio

from kirak.cli.ddl import generate_create_table
from kirak.core.context import set_user_context
from kirak.core.exceptions import PermissionDenied, ValidationError
from kirak.core.operations.create import _create
from kirak.core.operations.upsert import _upsert
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

_OWNER, _OTHER = 7, 8
_RULE = [{"role": "user", "condition": "owner_id = {user_id}"}]
_SCHEMA = {"slug": {"type": "string", "unique": True, "max_length": 50},
           "owner_id": {"type": "integer"}, "title": {"type": "string", "max_length": 50}}
MODELS = {
    "ups_owned": {"table": "ups_owned", "schema": _SCHEMA, "access": {"create": _RULE, "upsert": _RULE}},
    "ups_open": {"table": "ups_open", "schema": _SCHEMA,
                 "access": {"create": [{"role": "user"}], "upsert": [{"role": "user"}]}},
    "ups_soft": {"table": "ups_soft", "schema": _SCHEMA, "soft_delete": True,
                 "access": {"create": [{"role": "user"}], "upsert": [{"role": "user"}], "delete": [{"role": "user"}]}},
}


def _user(user_id):
    return {"role": "user", "user_id": user_id, "id": user_id, "token": None}


async def _sql(db, statement):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement)
            return await cur.fetchall() if statement.startswith("SELECT") else None


@pytest_asyncio.fixture(params=ENGINES)
async def engine(request, tmp_path_factory):
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine

    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory))
    await db.connect()
    for name, model in MODELS.items():
        await _sql(db, f"DROP TABLE IF EXISTS {name}")
        for statement in generate_create_table(name, model, request.param).split(";\n"):
            await _sql(db, statement)
    yield CrudEngine(models=MODELS, db_pool=db, auth=None)
    for name in MODELS:
        await _sql(db, f"DROP TABLE IF EXISTS {name}")
    await db.disconnect()


async def _rows(engine, table):
    return {r["slug"]: (r["id"], r["owner_id"], r["title"])
            for r in await _sql(engine.db, f"SELECT id, slug, owner_id, title FROM {table}")}


@pytest.mark.parametrize("table", MODELS)
async def test_insert_update_and_unchanged_update_return_the_id(engine, table):
    user = _user(_OWNER)
    inserted = await _upsert(engine, table, {"where": {"slug": "s"}, "data": {"owner_id": _OWNER, "title": "one"}}, user)
    row_id = (await _rows(engine, table))["s"][0]
    assert inserted["data"]["id"] == row_id
    updated = await _upsert(engine, table, {"where": {"slug": "s"}, "data": {"owner_id": _OWNER, "title": "two"}}, user)
    assert updated["data"]["id"] == row_id
    unchanged = await _upsert(engine, table, {"where": {"slug": "s"}, "data": {"owner_id": _OWNER, "title": "two"}}, user)
    assert unchanged["data"]["id"] == row_id
    assert (await _rows(engine, table))["s"] == (row_id, _OWNER, "two")


async def test_a_row_the_rule_does_not_allow_is_refused_and_kept(engine):
    await _create(engine, "ups_owned", {"data": {"slug": "theirs", "title": "kept"}}, _user(_OTHER))
    before = (await _rows(engine, "ups_owned"))["theirs"]
    with pytest.raises(PermissionDenied):
        await _upsert(engine, "ups_owned", {"where": {"slug": "theirs"}, "data": {"title": "taken"}}, _user(_OWNER))
    assert (await _rows(engine, "ups_owned"))["theirs"] == before


async def test_the_owner_updates_their_own_row(engine):
    created = await _create(engine, "ups_owned", {"data": {"slug": "mine", "title": "a"}}, _user(_OWNER))
    result = await _upsert(engine, "ups_owned", {"where": {"slug": "mine"}, "data": {"title": "b"}}, _user(_OWNER))
    assert result["data"]["id"] == created["data"]["id"]
    assert (await _rows(engine, "ups_owned"))["mine"][2] == "b"


async def test_a_soft_deleted_row_is_neither_updated_nor_revived(engine):
    """An upsert whose key belongs to a tombstone is refused with the error create
    gives for that key, and the tombstone keeps its values and stays deleted."""
    user = _user(_OWNER)
    await _upsert(engine, "ups_soft", {"where": {"slug": "s"}, "data": {"owner_id": _OWNER, "title": "one"}}, user)
    set_user_context(user)
    try:
        await engine.delete("ups_soft", {"slug": "s"})
    finally:
        set_user_context(None)
    with pytest.raises(ValidationError, match="already exists"):
        await _upsert(engine, "ups_soft", {"where": {"slug": "s"}, "data": {"owner_id": _OWNER, "title": "two"}}, user)
    [row] = await _sql(engine.db, "SELECT title, deleted_at FROM ups_soft WHERE slug = 's'")
    assert row["title"] == "one"
    assert row["deleted_at"] is not None

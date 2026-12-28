# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""REST update, delete, destroy and restore refuse a filter key that is not a model field,
and change no rows. SQLite runs without a server; MySQL and PostgreSQL need KIRAK_INTEGRATION=1."""
from __future__ import annotations

import os

import pytest
import pytest_asyncio

from kirak.cli.ddl import generate_create_table
from kirak.core.context import set_user_context
from kirak.core.database.factory import create_database_driver
from kirak.core.engine import CrudEngine
from kirak.core.exceptions import ValidationError
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

_ADMIN = {"id": 99, "user_id": 99, "role": "admin", "token": None}
_ALL = [{"role": "admin"}]
_SCHEMA = {"name": {"type": "string"}, "status": {"type": "string"}}
_ACCESS = {op: _ALL for op in ("fetch", "update", "delete", "destroy", "restore", "create")}
_MODELS = {
    "wf_items": {"table": "wf_items", "soft_delete": True, "schema": _SCHEMA, "access": _ACCESS},
    "wf_hard": {"table": "wf_hard", "schema": _SCHEMA, "access": _ACCESS},  # destroy needs a hard-delete model
}


@pytest_asyncio.fixture(params=ENGINES)
async def engine(request, tmp_path_factory):
    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory))
    await db.connect()

    async def execute(*statements):
        async with db.acquire() as conn:
            async with conn.cursor() as cur:
                for statement in statements:
                    await cur.execute(statement)

    drops = ["DROP TABLE IF EXISTS wf_items", "DROP TABLE IF EXISTS wf_hard"]
    await execute(*drops, *(generate_create_table(name, config, request.param) for name, config in _MODELS.items()))
    crud = CrudEngine(models=_MODELS, db_pool=db, auth=None)
    set_user_context(_ADMIN)
    for model in _MODELS:
        for name, status in (("a", "open"), ("b", "open"), ("c", "done")):
            await crud.create(model, {"name": name, "status": status})
    try:
        yield crud
    finally:
        await execute(*drops)
        await db.disconnect()


async def _rows(crud, model="wf_items"):
    set_user_context(_ADMIN)
    result = await crud.fetch(model, limit=100)
    return sorted((row["name"], row["status"]) for row in result["data"])


async def test_update_with_a_typo_key_is_refused_and_changes_nothing(engine):
    before = await _rows(engine)
    with pytest.raises(ValidationError, match="stauts"):
        await engine.update("wf_items", {"stauts": "open"}, {"status": "gone"})
    assert await _rows(engine) == before


async def test_delete_with_a_typo_key_is_refused_and_changes_nothing(engine):
    before = await _rows(engine)
    with pytest.raises(ValidationError, match="stauts"):
        await engine.delete("wf_items", {"stauts": "open"})
    assert await _rows(engine) == before


async def test_destroy_with_a_typo_key_is_refused_and_changes_nothing(engine):
    before = await _rows(engine, "wf_hard")
    with pytest.raises(ValidationError, match="stauts"):
        await engine.destroy("wf_hard", {"stauts": "open"})
    assert await _rows(engine, "wf_hard") == before


async def test_delete_with_a_control_word_is_refused(engine):
    before = await _rows(engine)
    with pytest.raises(ValidationError, match="limit"):
        await engine.delete("wf_items", {"status": "open", "limit": "1"})
    assert await _rows(engine) == before


async def test_restore_with_a_typo_key_is_refused_and_changes_nothing(engine):
    set_user_context(_ADMIN)
    await engine.delete("wf_items", {"name": "a"})
    before = await _rows(engine)
    with pytest.raises(ValidationError, match="nme"):
        await engine.restore("wf_items", {"nme": "a"}, {})
    assert await _rows(engine) == before


async def test_valid_filters_still_write(engine):
    set_user_context(_ADMIN)
    await engine.update("wf_items", {"status": "open"}, {"status": "shut"})
    assert await _rows(engine) == [("a", "shut"), ("b", "shut"), ("c", "done")]

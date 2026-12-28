# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Writes checked by a row rule on a database without transactions (tests/no_transaction_db.py).
Elsewhere the rows are read and locked in a transaction, then written; here there is neither, so the
check is part of the write statement: a write that would leave a row outside the rule changes
nothing."""
from __future__ import annotations

import pytest

from kirak.cli.ddl import generate_create_table
from kirak.core.context import user_context
from kirak.core.engine import CrudEngine
from kirak.core.exceptions import PermissionDenied
from kirak.core.utils import row_check
from tests import no_transaction_db

RULE = "owner_id = {user_id} OR team = 'shared'"
ROW_RULE = [{"role": "system"}, {"role": "user", "condition": RULE}]
MODELS = {
    "docs": {
        "table": "docs",
        "id_type": "integer",
        "soft_delete": True,
        "access": {
            "fetch": ROW_RULE, "update": ROW_RULE, "restore": ROW_RULE, "upsert": ROW_RULE,
            "create": [{"role": "system"}, {"role": "user"}],
        },
        "schema": {
            "owner_id": {"type": "integer"},
            "team": {"type": "string"},
            "title": {"type": "string"},
            "slug": {"type": "string", "unique": True},
        },
    },
}
ALICE = {"id": 1, "user_id": 1, "role": "user"}
ROWS = [(1, "a", "mine"), (2, "shared", "shared"), (2, "b", "theirs")]


@pytest.fixture
async def engine(tmp_path, monkeypatch):
    db = no_transaction_db.driver(tmp_path / "db.sqlite")
    await db.connect()
    async with db.acquire() as conn:
        for statement in generate_create_table("docs", MODELS["docs"], "sqlite").split(";\n"):
            await conn.execute(statement)
        for owner, team, slug in ROWS:
            await conn.execute("INSERT INTO docs (owner_id, team, title, slug) VALUES (?1, ?2, 'x', ?3)",
                               (owner, team, slug))
    yield CrudEngine(models=MODELS, db_pool=db, auth=None)
    await db.disconnect()


async def _as_alice(operation, *args):
    with user_context(ALICE):
        return (await operation("docs", *args))["data"]


async def _rows(engine):
    async with engine.db.acquire() as conn:
        cur = await conn.execute("SELECT slug, owner_id, team, deleted_at FROM docs ORDER BY id")
        return {row["slug"]: (row["owner_id"], row["team"], row["deleted_at"] is not None)
                for row in await cur.fetchall()}


async def test_update_inside_the_rule(engine):
    data = await _as_alice(engine.update, {"slug": "mine"}, {"team": "b"})
    assert data["updated_count"] == 1
    assert (await _rows(engine))["mine"] == (1, "b", False)


async def test_update_that_hands_the_row_away_is_refused(engine):
    with pytest.raises(PermissionDenied, match="outside your rows"):
        await _as_alice(engine.update, {"slug": "mine"}, {"owner_id": 2})
    assert (await _rows(engine))["mine"] == (1, "a", False)


async def test_update_of_a_shared_row_out_of_the_team_is_refused(engine):
    with pytest.raises(PermissionDenied, match="outside your rows"):
        await _as_alice(engine.update, {"slug": "shared"}, {"team": "b"})
    assert (await _rows(engine))["shared"] == (2, "shared", False)


async def test_a_multi_row_update_is_refused_whole(engine):
    """mine may move to team b, shared may not: neither changes."""
    with pytest.raises(PermissionDenied):
        await _as_alice(engine.update, {"title": "x"}, {"team": "b"})
    rows = await _rows(engine)
    assert (rows["mine"], rows["shared"]) == ((1, "a", False), (2, "shared", False))


async def test_update_of_no_row_is_not_a_refusal(engine):
    data = await _as_alice(engine.update, {"slug": "nope"}, {"team": "b"})
    assert data["updated_count"] == 0


async def test_the_write_statement_itself_refuses(engine, monkeypatch):
    """With the separate check out of the way (as if the row changed after it), the write
    still changes nothing."""
    async def no_check(*args, **kwargs):
        return None

    monkeypatch.setattr(row_check, "check_changed_rows", no_check)
    monkeypatch.setattr("kirak.core.operations.update.check_changed_rows", no_check)
    data = await _as_alice(engine.update, {"slug": "mine"}, {"owner_id": 2})
    assert data["updated_count"] == 0
    assert (await _rows(engine))["mine"] == (1, "a", False)


async def test_restore_checks_the_restored_values(engine):
    async with engine.db.acquire() as conn:
        await conn.execute("UPDATE docs SET deleted_at = CURRENT_TIMESTAMP WHERE slug = 'mine'")
    with pytest.raises(PermissionDenied, match="outside your rows"):
        await _as_alice(engine.restore, {"slug": "mine"}, {"owner_id": 2})
    assert (await _rows(engine))["mine"] == (1, "a", True)
    data = await _as_alice(engine.restore, {"slug": "mine"}, {"team": "b"})
    assert data["restored_count"] == 1
    assert (await _rows(engine))["mine"] == (1, "b", False)


async def test_upsert_onto_a_row_it_would_take_out_of_the_rule_is_refused(engine):
    with pytest.raises(PermissionDenied):
        await _as_alice(engine.upsert, {"slug": "shared"}, {"team": "b", "title": "t"})
    assert (await _rows(engine))["shared"] == (2, "shared", False)


async def test_upsert_inside_the_rule(engine):
    data = await _as_alice(engine.upsert, {"slug": "mine"}, {"team": "c", "title": "t"})
    assert data["id"] == 1
    assert (await _rows(engine))["mine"] == (1, "c", False)

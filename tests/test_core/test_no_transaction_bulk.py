# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Bulk create, update, delete and destroy on a database without
transactions (tests/no_transaction_db.py). It has no transactions and takes at most 100 values per statement, so a
bulk write needs several statements; they go in one batch(): all apply or none."""
from __future__ import annotations

import pytest

from kirak.cli.ddl import generate_create_table
from kirak.core.context import as_system
from kirak.core.engine import CrudEngine
from kirak.core.exceptions import DatabaseError
from tests import no_transaction_db

ACCESS = {op: [{"role": "system"}] for op in ("fetch", "create", "update", "delete", "destroy")}
MODELS = {
    "items": {
        "table": "items",
        "soft_delete": True,
        "access": ACCESS,
        "schema": {"title": {"type": "string"}, "slug": {"type": "string", "unique": True}},
    },
    "notes": {"table": "notes", "id_type": "integer", "access": ACCESS, "schema": {"title": {"type": "string"}}},
}
COUNT = 250  # several statements for every bulk operation at 100 values


@pytest.fixture
async def engine(tmp_path, monkeypatch):
    db = no_transaction_db.driver(tmp_path / "db.sqlite")
    await db.connect()
    async with db.acquire() as conn:
        for name, config in MODELS.items():
            for statement in generate_create_table(name, config, "sqlite").split(";\n"):
                await conn.execute(statement)
    yield CrudEngine(models=MODELS, db_pool=db, auth=None)
    await db.disconnect()


async def _as_system(operation, model, *args, **kwargs):
    with as_system():
        return await operation(model, *args, **kwargs)


async def _count(engine, table, where="1 = 1"):
    async with engine.db.acquire() as conn:
        cur = await conn.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE {where}")
        return (await cur.fetchall())[0]["n"]


async def _create_items(engine, count=COUNT):
    result = await _as_system(engine.create, "items", [{"title": f"t{i}", "slug": f"s{i}"} for i in range(count)])
    return result["data"]


async def test_bulk_create_in_several_statements(engine):
    data = await _create_items(engine)
    assert data["inserted_count"] == COUNT
    assert len(data["inserted_ids"]) == COUNT and len(set(data["inserted_ids"])) == COUNT
    assert await _count(engine, "items") == COUNT


async def test_bulk_create_writes_nothing_when_a_statement_fails(engine):
    records = [{"title": f"t{i}", "slug": f"s{i}"} for i in range(COUNT)]
    records[-1]["slug"] = "s0"  # a duplicate within the request: only the database sees it
    with pytest.raises(DatabaseError):
        await _as_system(engine.create, "items", records)
    assert await _count(engine, "items") == 0


async def test_bulk_update_in_several_statements(engine):
    ids = (await _create_items(engine))["inserted_ids"]
    records = [{"id": i, "title": "new"} for i in ids] + [{"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "title": "new"}]
    data = (await _as_system(engine.update, "items", data=records))["data"]
    assert data["updated_count"] == COUNT
    assert sorted(data["updated_ids"]) == sorted(ids)
    assert [f["error"] for f in data["failed_records"]] == ["Record not found or no changes made"]
    assert await _count(engine, "items", "title = 'new'") == COUNT


async def test_bulk_update_writes_nothing_when_a_statement_fails(engine):
    ids = (await _create_items(engine))["inserted_ids"]
    records = [{"id": i, "title": "new"} for i in ids]
    records[-1]["slug"] = "s0"  # unique violation in the last statement
    with pytest.raises(DatabaseError):
        await _as_system(engine.update, "items", data=records)
    assert await _count(engine, "items", "title = 'new'") == 0


async def test_bulk_delete_in_several_statements(engine):
    ids = (await _create_items(engine))["inserted_ids"]
    data = (await _as_system(engine.delete, "items", {"id__in": ids}))["data"]
    assert data["deleted_count"] == COUNT
    assert await _count(engine, "items", "deleted_at IS NOT NULL") == COUNT


async def test_bulk_destroy_in_several_statements(engine):
    created = await _as_system(engine.create, "notes", [{"title": f"n{i}"} for i in range(COUNT)])
    ids = created["data"]["inserted_ids"]
    data = (await _as_system(engine.destroy, "notes", {"id__in": ids}))["data"]
    assert data["deleted_count"] == COUNT
    assert await _count(engine, "notes") == 0


async def test_batch_returns_a_cursor_per_statement(engine):
    async with engine.db.acquire() as conn:
        insert, update = await conn.batch([
            ("INSERT INTO notes (title) VALUES (?1), (?2) RETURNING title", ("a", "b")),
            ("UPDATE notes SET title = 'c'", None),
        ])
    assert [row["title"] for row in await insert.fetchall()] == ["a", "b"]
    assert (insert.rowcount, update.rowcount) == (2, 2)

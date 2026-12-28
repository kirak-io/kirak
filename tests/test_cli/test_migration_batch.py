# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A migration's statements and its kirak_migrations row in one batch() on a
database without transactions (tests/no_transaction_db.py), with the SQL makemigrations writes."""
from __future__ import annotations

import pytest

from kirak.cli.migration_diff import _strict_statements
from kirak.cli.ddl import generate_migration_sql
from kirak.cli.sql_split import split_statements
from kirak.core.builtin_models import load_builtin_models
from kirak.core.database.exceptions import DatabaseError
from kirak.core.utils.ids import with_id_types
from tests import no_transaction_db

NOTES = {"notes": {"table": "notes", "id_type": "integer", "schema": {"title": {"type": "string", "max_length": 100}}}}
WITH_BODY = {"notes": {**NOTES["notes"], "schema": {**NOTES["notes"]["schema"], "body": {"type": "text"}}}}


def _created(models):
    return split_statements(generate_migration_sql(models)["sqlite"], "sqlite")


def _changed(old, new):
    return [statement for block in _strict_statements(old, old, new, "sqlite", [])
            for statement in split_statements(block, "sqlite")]


@pytest.fixture
async def d1(tmp_path):
    driver = no_transaction_db.driver(tmp_path / "db.sqlite")
    await driver.connect()
    yield driver
    await driver.disconnect()


async def _sql(driver, query):
    async with driver.acquire() as conn:
        return await (await conn.execute(query, None)).fetchall()


async def _versions(driver):
    return [row["version"] for row in await _sql(driver, "SELECT version FROM kirak_migrations ORDER BY id")]


async def test_an_added_column_keeps_the_rows(d1):
    assert await no_transaction_db.apply_batch(d1, "v1", "initial", _created(NOTES))
    await _sql(d1, "INSERT INTO notes (title) VALUES ('kept')")
    assert await no_transaction_db.apply_batch(d1, "v2", "add_body", _changed(NOTES, WITH_BODY))
    assert await _sql(d1, "SELECT title, body FROM notes") == [{"title": "kept", "body": None}]
    assert await _versions(d1) == ["v1", "v2"]


async def test_a_dropped_column_rebuilds_the_table_with_the_rows_kept(d1):
    assert await no_transaction_db.apply_batch(d1, "v1", "initial", _created(WITH_BODY))
    await _sql(d1, "INSERT INTO notes (title, body) VALUES ('kept', 'goes')")
    assert await no_transaction_db.apply_batch(d1, "v2", "drop_body", _changed(WITH_BODY, NOTES))
    assert await _sql(d1, "SELECT id, title FROM notes") == [{"id": 1, "title": "kept"}]
    columns = [row["name"] for row in await _sql(d1, "SELECT name FROM pragma_table_info('notes')")]
    assert "body" not in columns
    tables = {row["name"] for row in await _sql(d1, "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "notes__kirak_new" not in tables


async def test_every_modules_tables_apply(d1):
    modules = ["scheduler", "payments", "notifications", "integrations", "ai", "storage", "vector"]
    models = with_id_types({**NOTES, **load_builtin_models(modules, NOTES)})
    assert await no_transaction_db.apply_batch(d1, "v1", "initial", _created(models))
    tables = {row["name"] for row in await _sql(d1, "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {config.get("table") or name for name, config in models.items()} <= tables


async def test_an_applied_version_is_not_applied_again(d1):
    assert await no_transaction_db.apply_batch(d1, "v1", "initial", _created(NOTES))
    assert not await no_transaction_db.apply_batch(d1, "v1", "initial", _created(NOTES))


async def test_a_failing_statement_leaves_the_database_as_it_was(d1):
    assert await no_transaction_db.apply_batch(d1, "v1", "initial", _created(NOTES))
    statements = ['ALTER TABLE "notes" ADD COLUMN "body" TEXT', 'ALTER TABLE "missing" ADD COLUMN "x" TEXT']
    with pytest.raises(DatabaseError):
        await no_transaction_db.apply_batch(d1, "v2", "broken", statements)
    columns = [row["name"] for row in await _sql(d1, "SELECT name FROM pragma_table_info('notes')")]
    assert "body" not in columns and await _versions(d1) == ["v1"]

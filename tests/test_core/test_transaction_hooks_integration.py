# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""transaction() blocks on live MySQL, PostgreSQL and SQLite. Hooks run
outside the block: a hook's write uses its own connection, so a rollback of the block does not
undo it; on SQLite that write fails at once instead (the block holds the database write lock). Reads in
the block use its connection, so they see its uncommitted writes. After a failed statement
PostgreSQL refuses the rest of the transaction, and Kirak says so instead of committing nothing
silently.

Requires KIRAK_INTEGRATION=1 and tests/docker-compose.yml; skipped otherwise.
"""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest
import pytest_asyncio

from kirak.cli.ddl import generate_create_table
from kirak.core.context import as_system
from kirak.core.exceptions import TransactionAbortedError, TransactionHookWriteError, ValidationError
from kirak.core.utils.db_conn import transaction
from kirak.kirak_instance import Kirak
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

_ACCESS = {op: [{"role": "system"}] for op in ("fetch", "search", "count", "exists", "create")}
MODELS = {
    "txn_notes": {"table": "txn_notes", "id_type": "integer", "schema": {"slug": {"type": "string", "max_length": 50, "searchable": True, "unique": True}}, "access": _ACCESS},
    "txn_audit": {"table": "txn_audit", "id_type": "integer", "schema": {"note_id": {"type": "integer"}}, "access": _ACCESS},
}


async def _sql(db, statement):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement)


async def _drop(db):
    for table in MODELS:
        await _sql(db, f"DROP TABLE IF EXISTS {table}")


@pytest_asyncio.fixture(params=ENGINES)
async def engine(request, tmp_path_factory):
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine

    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory, pool_max=4))
    await db.connect()
    await _drop(db)
    for table, model in MODELS.items():
        for statement in generate_create_table(table, model, request.param).split(";\n"):
            await _sql(db, statement)
    yield CrudEngine(models=MODELS, db_pool=db, auth=None)
    await _drop(db)
    await db.disconnect()


async def _rows(engine, model):
    with as_system():
        return (await engine.fetch(model, limit=100))["data"]


async def test_a_hook_write_is_not_part_of_the_transaction(engine, request):
    async def write_audit(result):
        with as_system():
            await engine.create("txn_audit", {"note_id": result["data"]["id"]})

    engine.on("txn_notes").hook("after_create")(write_audit)
    sqlite = request.node.callspec.params["engine"] == "sqlite"
    expected = TransactionHookWriteError if sqlite else RuntimeError
    with pytest.raises(expected):
        async with transaction(engine.db):
            with as_system():
                await engine.create("txn_notes", {"slug": "a"})
            raise RuntimeError("later step failed")
    assert await _rows(engine, "txn_notes") == []
    assert len(await _rows(engine, "txn_audit")) == (0 if sqlite else 1)  # survived the rollback


async def _reads(engine):
    with as_system():
        return (
            len((await engine.fetch("txn_notes", {"slug": "a"}))["data"]),
            len((await engine.search("txn_notes", "a"))["data"]),
            (await engine.count("txn_notes", {"slug": "a"}))["data"]["count"],
            (await engine.exists("txn_notes", {"slug": "a"}))["data"]["exists"],
        )


async def test_reads_in_the_block_see_its_uncommitted_writes(engine):
    with pytest.raises(RuntimeError):
        async with transaction(engine.db):
            with as_system():
                await engine.create("txn_notes", {"slug": "a"})
            assert await _reads(engine) == (1, 1, 1, True)
            raise RuntimeError("roll back")
    assert await _reads(engine) == (0, 0, 0, False)


async def _graphql(engine, query):
    with as_system():
        return (await engine.graphql({"query": query}))["data"]


async def test_graphql_in_the_block_joins_it(engine):
    """A mutation and a query made inside the block use its transaction."""
    with pytest.raises(RuntimeError):
        async with transaction(engine.db):
            await _graphql(engine, 'mutation { createTxnNotes(input: { slug: "a" }) { id } }')
            assert len((await _graphql(engine, '{ txn_notes(slug: "a") { id } }'))["txn_notes"]) == 1
            raise RuntimeError("roll back")
    assert await _rows(engine, "txn_notes") == []


async def _create_note(engine, slug):
    with as_system():
        await engine.create("txn_notes", {"slug": slug})


async def _slugs(engine):
    return sorted(row["slug"] for row in await _rows(engine, "txn_notes"))


async def test_after_a_caught_failure_postgres_refuses_the_next_write(engine, request):
    postgres = request.node.callspec.params["engine"] == "postgres"
    await _create_note(engine, "taken")
    with pytest.raises(TransactionAbortedError if postgres else RuntimeError):
        async with transaction(engine.db):
            await _create_note(engine, "a")
            with pytest.raises(ValidationError):
                await _create_note(engine, "taken")
            await _create_note(engine, "b")  # PostgreSQL: refused at once
            raise RuntimeError("MySQL and SQLite took it; roll back")
    assert await _slugs(engine) == ["taken"]


async def test_after_a_caught_failure_postgres_does_not_commit_silently(engine, request):
    postgres = request.node.callspec.params["engine"] == "postgres"
    await _create_note(engine, "taken")

    async def write_and_catch_the_duplicate():
        async with transaction(engine.db):
            await _create_note(engine, "a")
            with pytest.raises(ValidationError):
                await _create_note(engine, "taken")

    if postgres:
        with pytest.raises(TransactionAbortedError):  # PostgreSQL rolled "a" back
            await write_and_catch_the_duplicate()
        assert await _slugs(engine) == ["taken"]
    else:
        await write_and_catch_the_duplicate()
        assert await _slugs(engine) == ["a", "taken"]


async def _note_and_audit(engine, slug):
    """Writes to two models, the second naming the first's row."""
    with as_system():
        note = await engine.create("txn_notes", {"slug": slug})
        await engine.create("txn_audit", {"note_id": note["data"]["id"]})


async def test_writes_to_several_models_commit_or_roll_back_together(engine):
    async with transaction(engine.db):
        await _note_and_audit(engine, "a")
    with pytest.raises(RuntimeError):
        async with transaction(engine.db):
            await _note_and_audit(engine, "b")
            raise RuntimeError("roll back")
    assert await _slugs(engine) == ["a"]
    assert len(await _rows(engine, "txn_audit")) == 1


async def test_a_decorated_function_called_from_another_joins_its_transaction(engine):
    decorated = Kirak.transaction(SimpleNamespace(db=engine.db))

    @decorated
    async def inner():
        await _note_and_audit(engine, "a")

    @decorated
    async def outer():
        await inner()
        raise RuntimeError("outer fails after inner returned")

    with pytest.raises(RuntimeError):
        await outer()
    assert await _slugs(engine) == []
    assert await _rows(engine, "txn_audit") == []


async def test_a_hook_reads_committed_rows_only(engine):
    seen = []

    async def count_notes(result):
        with as_system():
            seen.append((await engine.count("txn_notes"))["data"]["count"])

    engine.on("txn_notes").hook("after_create")(count_notes)
    async with transaction(engine.db):
        with as_system():
            await engine.create("txn_notes", {"slug": "a"})
    assert seen == [0]  # its own connection: the transaction had not committed yet
    assert await _slugs(engine) == ["a"]

# SPDX-License-Identifier: Apache-2.0
"""kirak.core.utils.db_conn.transaction and @kirak.transaction(): model writes made through
the facade share one transaction, and their hooks run outside it, on a real database (SQLite)."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from kirak.core.context import as_system
from kirak.core.exceptions import TransactionConcurrentUseError, TransactionHookWriteError, ValidationError
from kirak.core.utils.db_conn import active_connection, transaction
from kirak.kirak_instance import Kirak
from tests.db_engines import sqlite_engine

_ACCESS = {op: [{"role": "system"}] for op in ("fetch", "search", "count", "exists", "create", "update", "destroy")}
MODELS = {
    "notes": {"table": "notes", "id_type": "integer", "schema": {"slug": {"type": "string", "unique": True, "searchable": True}}, "access": _ACCESS},
    "audit": {"table": "audit", "id_type": "integer", "schema": {"note_id": {"type": "integer"}}, "access": _ACCESS},
}


@pytest.fixture
async def kirak(tmp_path):
    engine = await sqlite_engine(tmp_path / "kirak.db", MODELS)
    yield engine
    await engine.db.disconnect()


async def _slugs(kirak):
    with as_system():
        return sorted(row["slug"] for row in (await kirak.fetch("notes", limit=100))["data"])


async def test_writes_commit_together(kirak):
    async with transaction(kirak.db):
        with as_system():
            await kirak.create("notes", {"slug": "a"})
            await kirak.update("notes", {"slug": "a"}, {"slug": "b"})
    assert await _slugs(kirak) == ["b"]
    assert active_connection() is None


async def test_a_failure_rolls_back_every_write(kirak):
    with pytest.raises(ValidationError):
        async with transaction(kirak.db):
            with as_system():
                await kirak.create("notes", {"slug": "a"})
                await kirak.create("notes", {"slug": "a"})  # duplicate: 400
    assert await _slugs(kirak) == []


async def test_hooks_run_at_their_operation_and_a_rollback_does_not_skip_them(kirak):
    calls = []

    async def before_create(payload):
        calls.append(("before", active_connection()))

    async def after_create(result):
        calls.append(("after", active_connection()))

    kirak.on("notes").hook("before_create")(before_create)
    kirak.on("notes").hook("after_create")(after_create)
    with pytest.raises(RuntimeError):
        async with transaction(kirak.db):
            with as_system():
                await kirak.create("notes", {"slug": "a"})
            assert calls == [("before", None), ("after", None)]  # ran already, outside the transaction
            raise RuntimeError("later step failed")
    assert await _slugs(kirak) == []
    assert len(calls) == 2


async def test_a_hook_reads_committed_rows_only(kirak):
    seen = []

    async def after_create(result):
        with as_system():
            seen.append(len((await kirak.fetch("notes"))["data"]))

    kirak.on("notes").hook("after_create")(after_create)
    async with transaction(kirak.db):
        with as_system():
            await kirak.create("notes", {"slug": "a"})
    assert seen == [0]  # its own connection: the transaction had not committed yet
    assert await _slugs(kirak) == ["a"]


async def test_on_sqlite_a_hook_write_inside_a_transaction_fails_at_once(kirak):
    async def write_audit(result):
        with as_system():
            await kirak.create("audit", {"note_id": result["data"]["id"]})

    kirak.on("notes").hook("after_create")(write_audit)
    with pytest.raises(TransactionHookWriteError) as exc_info:
        async with transaction(kirak.db):
            with as_system():
                await kirak.create("notes", {"slug": "a"})
    assert exc_info.value.code == "TRANSACTION_HOOK_WRITE"
    assert "'write_audit'" in exc_info.value.message
    assert await _slugs(kirak) == []  # the error rolled the transaction back

    with as_system():
        await kirak.create("notes", {"slug": "b"})  # outside a transaction the hook writes
        assert len((await kirak.fetch("audit"))["data"]) == 1


async def test_on_sqlite_a_hook_opening_a_transaction_inside_one_fails_at_once(kirak):
    async def in_own_transaction(result):
        async with transaction(kirak.db):
            pass

    kirak.on("notes").hook("after_create")(in_own_transaction)
    with pytest.raises(TransactionHookWriteError):
        async with transaction(kirak.db):
            with as_system():
                await kirak.create("notes", {"slug": "a"})


async def test_a_nested_block_joins_the_outer_one(kirak):
    with pytest.raises(RuntimeError):
        async with transaction(kirak.db) as outer:
            async with transaction(kirak.db) as inner:
                assert inner is outer
                with as_system():
                    await kirak.create("notes", {"slug": "a"})
            raise RuntimeError("outer fails after the inner block ended")
    assert await _slugs(kirak) == []


def _decorator(db):
    """kirak.transaction() reads only kirak.db, so a stand-in facade carries the engine's."""
    return Kirak.transaction(SimpleNamespace(db=db))


async def test_the_decorator_commits_when_the_function_returns(kirak):
    @_decorator(kirak.db)
    async def add_two():
        with as_system():
            await kirak.create("notes", {"slug": "a"})
            await kirak.create("notes", {"slug": "b"})
        return "done"

    assert await add_two() == "done"
    assert add_two.__name__ == "add_two"
    assert await _slugs(kirak) == ["a", "b"]


async def test_the_decorator_rolls_back_when_the_function_raises(kirak):
    @_decorator(kirak.db)
    async def add_then_fail():
        with as_system():
            await kirak.create("notes", {"slug": "a"})
        raise RuntimeError("later step failed")

    with pytest.raises(RuntimeError):
        await add_then_fail()
    assert await _slugs(kirak) == []


async def test_a_decorated_function_called_from_another_joins_its_transaction(kirak):
    decorated = _decorator(kirak.db)

    @decorated
    async def inner():
        with as_system():
            await kirak.create("notes", {"slug": "a"})

    @decorated
    async def outer():
        await inner()
        raise RuntimeError("outer fails after inner returned")

    with pytest.raises(RuntimeError):
        await outer()
    assert await _slugs(kirak) == []


async def test_the_decorator_reads_the_database_when_called_not_when_applied(kirak):
    facade = SimpleNamespace(db=None)

    @Kirak.transaction(facade)
    async def add():
        with as_system():
            await kirak.create("notes", {"slug": "a"})

    with pytest.raises(RuntimeError, match="not connected"):
        await add()
    facade.db = kirak.db
    await add()
    assert await _slugs(kirak) == ["a"]


def test_the_decorator_refuses_a_sync_function():
    with pytest.raises(TypeError, match="async function"):
        @_decorator(None)
        def not_async():
            pass


async def _reads(kirak):
    """What each read operation sees of note "a"."""
    with as_system():
        return (
            len((await kirak.fetch("notes", {"slug": "a"}))["data"]),
            len((await kirak.search("notes", "a"))["data"]),
            (await kirak.count("notes", {"slug": "a"}))["data"]["count"],
            (await kirak.exists("notes", {"slug": "a"}))["data"]["exists"],
        )


async def test_reads_inside_a_transaction_see_its_uncommitted_writes(kirak):
    with pytest.raises(RuntimeError):
        async with transaction(kirak.db):
            with as_system():
                await kirak.create("notes", {"slug": "a"})
            assert await _reads(kirak) == (1, 1, 1, True)
            raise RuntimeError("roll back")
    assert await _reads(kirak) == (0, 0, 0, False)


_READ_MODULES = ("fetch", "search", "count", "exists")


async def test_reads_inside_a_transaction_skip_the_query_cache(kirak):
    get_cached = AsyncMock(return_value=None)
    set_cached = AsyncMock()
    patches = []
    for name in _READ_MODULES:
        module = f"kirak.core.operations.{name}"
        patches += [
            patch(f"{module}.resolve_cache_config", return_value={"ttl_seconds": 60}),
            patch(f"{module}.get_cached", get_cached),
            patch(f"{module}.set_cached", set_cached),
        ]
    for p in patches:
        p.start()
    try:
        async with transaction(kirak.db):
            with as_system():
                await kirak.create("notes", {"slug": "a"})
            await _reads(kirak)
        get_cached.assert_not_awaited()
        set_cached.assert_not_awaited()

        await _reads(kirak)  # outside a transaction: each read checks and fills the cache
        assert get_cached.await_count == len(_READ_MODULES)
        assert set_cached.await_count == len(_READ_MODULES)
    finally:
        for p in patches:
            p.stop()


async def _graphql(kirak, query):
    with as_system():
        return (await kirak.graphql({"query": query}))["data"]


async def test_a_graphql_mutation_and_query_inside_a_transaction_join_it(kirak):
    with pytest.raises(RuntimeError):
        async with transaction(kirak.db):
            await _graphql(kirak, 'mutation { createNotes(input: { slug: "a" }) { id } }')
            assert len((await _graphql(kirak, '{ notes(slug: "a") { id } }'))["notes"]) == 1
            raise RuntimeError("roll back")
    assert await _slugs(kirak) == []


async def test_on_sqlite_a_single_root_graphql_mutation_lets_its_hook_write(kirak):
    async def write_audit(result):
        with as_system():
            await kirak.create("audit", {"note_id": result["data"]["id"]})

    kirak.on("notes").hook("after_create")(write_audit)
    await _graphql(kirak, 'mutation { createNotes(input: { slug: "a" }) { id } }')
    with as_system():
        assert len((await kirak.fetch("audit"))["data"]) == 1


async def test_on_sqlite_a_hook_write_in_a_multi_root_graphql_mutation_fails_at_once(kirak):
    async def write_audit(result):
        with as_system():
            await kirak.create("audit", {"note_id": result["data"]["id"]})

    kirak.on("notes").hook("after_create")(write_audit)
    with pytest.raises(TransactionHookWriteError):
        await _graphql(kirak, 'mutation { a: createNotes(input: { slug: "a" }) { id } '
                              'b: createNotes(input: { slug: "b" }) { id } }')
    assert await _slugs(kirak) == []


async def test_on_commit_runs_after_the_commit_in_order(kirak):
    seen = []

    async def first():
        seen.append(("first", await _slugs(kirak), active_connection()))

    def second():
        seen.append(("second",))

    @_decorator(kirak.db)
    async def add():
        with as_system():
            await kirak.create("notes", {"slug": "a"})
        await Kirak.on_commit(None, first)
        await Kirak.on_commit(None, second)
        assert seen == []  # not before the commit

    await add()
    assert seen == [("first", ["a"], None), ("second",)]  # the row committed, outside the transaction


async def test_on_commit_is_dropped_on_rollback(kirak):
    seen = []

    with pytest.raises(RuntimeError):
        async with transaction(kirak.db):
            await Kirak.on_commit(None, lambda: seen.append("ran"))
            raise RuntimeError("roll back")
    assert seen == []


async def test_on_commit_in_a_nested_block_waits_for_the_outer_commit(kirak):
    seen = []

    async with transaction(kirak.db):
        async with transaction(kirak.db):
            await Kirak.on_commit(None, lambda: seen.append("ran"))
        assert seen == []
    assert seen == ["ran"]


async def test_on_commit_outside_a_transaction_runs_at_once():
    seen = []

    async def record():
        seen.append("ran")

    await Kirak.on_commit(None, record)
    await Kirak.on_commit(None, lambda: record())  # a lambda returning a coroutine is awaited
    assert seen == ["ran", "ran"]


async def test_on_commit_in_a_hook_waits_for_the_transaction_it_set_aside(kirak):
    seen = []

    async def count_notes():
        with as_system():
            seen.append(len((await kirak.fetch("notes"))["data"]))

    async def after_create(result):
        await Kirak.on_commit(None, count_notes)

    kirak.on("notes").hook("after_create")(after_create)
    async with transaction(kirak.db):
        with as_system():
            await kirak.create("notes", {"slug": "a"})
        assert seen == []
    assert seen == [1]  # ran after the commit: the new row is there


async def test_on_commit_in_a_hook_is_dropped_when_the_transaction_rolls_back(kirak):
    seen = []

    async def after_create(result):
        await Kirak.on_commit(None, lambda: seen.append("hook"))

    kirak.on("notes").hook("after_create")(after_create)
    with pytest.raises(RuntimeError):
        async with transaction(kirak.db):
            with as_system():
                await kirak.create("notes", {"slug": "a"})
            raise RuntimeError("roll back")
    assert seen == []


async def test_on_commit_in_a_hook_outside_a_transaction_runs_at_once(kirak):
    seen = []

    async def after_create(result):
        await Kirak.on_commit(None, lambda: seen.append("hook"))

    kirak.on("notes").hook("after_create")(after_create)
    with as_system():
        await kirak.create("notes", {"slug": "a"})
    assert seen == ["hook"]


async def test_a_failing_on_commit_callback_is_logged_and_the_rest_run(kirak, caplog):
    seen = []

    def broken():
        raise ValueError("mail server down")

    async with transaction(kirak.db):
        with as_system():
            await kirak.create("notes", {"slug": "a"})
        await Kirak.on_commit(None, broken)
        await Kirak.on_commit(None, lambda: seen.append("after"))
    assert seen == ["after"]
    assert await _slugs(kirak) == ["a"]
    assert any("'broken' failed" in r.getMessage() and r.exc_info for r in caplog.records)


async def test_on_commit_refuses_a_non_callable():
    with pytest.raises(TypeError, match="callable"):
        await Kirak.on_commit(None, "send_email")


async def test_concurrent_operations_in_a_transaction_are_refused(kirak):
    with pytest.raises(TransactionConcurrentUseError):
        async with transaction(kirak.db):
            with as_system():
                await asyncio.gather(
                    kirak.create("notes", {"slug": "a"}),
                    kirak.create("notes", {"slug": "b"}),
                )
    assert await _slugs(kirak) == []


async def test_operations_awaited_one_at_a_time_are_not_refused(kirak):
    async with transaction(kirak.db):
        with as_system():
            for slug in ("a", "b"):
                await kirak.create("notes", {"slug": slug})
            await kirak.fetch("notes")
    assert await _slugs(kirak) == ["a", "b"]


async def test_concurrent_operations_outside_a_transaction_are_not_refused(kirak):
    with as_system():
        await asyncio.gather(
            kirak.create("notes", {"slug": "a"}),
            kirak.create("notes", {"slug": "b"}),
        )
    assert await _slugs(kirak) == ["a", "b"]

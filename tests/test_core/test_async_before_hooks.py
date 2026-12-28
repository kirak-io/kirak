# SPDX-License-Identifier: Apache-2.0
"""An async before_* hook that raises or times out refuses the operation, over the facade and
GraphQL: it can await a read to decide, and nothing is written. On SQLite always, and on MySQL and
PostgreSQL with KIRAK_INTEGRATION=1 and tests/docker-compose.yml running."""
import asyncio
import os

import pytest

from kirak.cli.ddl import generate_create_table
from kirak.core.context import as_system
from kirak.core.database.factory import create_database_driver
from kirak.core.engine import CrudEngine
from kirak.core.exceptions import KirakException, ValidationError
from tests.db_engines import ENGINES, connect_config

_ACCESS = {op: [{"role": "system"}] for op in
           ("fetch", "search", "count", "exists", "create", "update", "delete", "destroy")}
MODELS = {
    "notes": {"table": "abh_notes", "schema": {"slug": {"type": "string", "unique": True}}, "access": _ACCESS},
    "blocked": {"table": "abh_blocked", "schema": {"slug": {"type": "string"}}, "access": _ACCESS},
}


async def _run(db, statement):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement)


async def _drop_tables(db):
    for config in MODELS.values():
        await _run(db, f"DROP TABLE IF EXISTS {config['table']}")


@pytest.fixture(params=ENGINES)
async def kirak(request, tmp_path_factory):
    engine_name = request.param
    if engine_name != "sqlite" and not os.getenv("KIRAK_INTEGRATION"):
        pytest.skip("KIRAK_INTEGRATION not set")
    db = create_database_driver(engine_name, connect_config(engine_name, tmp_path_factory, pool_max=4))
    await db.connect()
    await _drop_tables(db)
    for name, config in MODELS.items():
        for statement in generate_create_table(name, config, engine_name).split(";\n"):
            if statement.strip():
                await _run(db, statement)
    yield CrudEngine(models=MODELS, db_pool=db, auth=None)
    await _drop_tables(db)
    await db.disconnect()


async def _slugs(kirak):
    with as_system():
        return sorted(row["slug"] for row in (await kirak.fetch("notes", limit=100))["data"])


async def _graphql(kirak, query):
    with as_system():
        return await kirak.graphql({"query": query})


def _refuse_blocked_slugs(kirak):
    """An async before_create that awaits a read to decide, as a guard on another table would."""
    async def refuse_blocked(payload):
        with as_system():
            found = await kirak.exists("blocked", {"slug": payload["data"]["slug"]})
            if found["data"]["exists"]:
                raise ValidationError("That slug is blocked")
        return payload
    return refuse_blocked


async def _block(kirak, slug):
    with as_system():
        await kirak.create("blocked", {"slug": slug})


class TestFacade:
    async def test_a_before_create_that_reads_and_raises_refuses_the_write(self, kirak):
        await _block(kirak, "spam")
        kirak.on("notes").hook("before_create")(_refuse_blocked_slugs(kirak))
        with as_system(), pytest.raises(ValidationError, match="blocked"):
            await kirak.create("notes", {"slug": "spam"})
        with as_system():
            await kirak.create("notes", {"slug": "fine"})
        assert await _slugs(kirak) == ["fine"]

    async def test_a_before_update_that_raises_refuses_the_update(self, kirak):
        with as_system():
            await kirak.create("notes", {"slug": "a"})

        async def frozen(payload):
            raise ValidationError("Notes are frozen")

        kirak.on("notes").hook("before_update")(frozen)
        with as_system(), pytest.raises(ValidationError):
            await kirak.update("notes", {"slug": "a"}, {"slug": "b"})
        assert await _slugs(kirak) == ["a"]

    async def test_a_before_destroy_that_raises_refuses_the_delete(self, kirak):
        with as_system():
            await kirak.create("notes", {"slug": "a"})

        async def keep(payload):
            raise ValidationError("Notes are kept")

        kirak.on("notes").hook("before_destroy")(keep)
        with as_system(), pytest.raises(ValidationError):
            await kirak.destroy("notes", {"slug": "a"})
        assert await _slugs(kirak) == ["a"]

    async def test_a_before_create_that_times_out_refuses_with_504(self, kirak, monkeypatch):
        async def slow_check(payload):
            await asyncio.sleep(100)

        monkeypatch.setattr("kirak.core.base_module._hook_timeout_seconds", 0.01)
        kirak.on("notes").hook("before_create")(slow_check)
        with as_system(), pytest.raises(KirakException) as exc:
            await kirak.create("notes", {"slug": "a"})
        assert (exc.value.code, exc.value.status_code) == ("HOOK_TIMEOUT", 504)
        assert await _slugs(kirak) == []

    async def test_an_after_create_that_raises_does_not_fail_the_write(self, kirak):
        async def broken_side_effect(result):
            raise RuntimeError("mail server down")

        kirak.on("notes").hook("after_create")(broken_side_effect)
        with as_system():
            result = await kirak.create("notes", {"slug": "a"})
        assert result["status"] == "success"
        assert await _slugs(kirak) == ["a"]


class TestGraphQL:
    async def test_a_before_create_that_raises_refuses_the_mutation(self, kirak):
        await _block(kirak, "spam")
        kirak.on("notes").hook("before_create")(_refuse_blocked_slugs(kirak))
        with pytest.raises(ValidationError, match="blocked"):
            await _graphql(kirak, 'mutation { createNotes(input: { slug: "spam" }) { id } }')
        assert await _slugs(kirak) == []

    async def test_a_refusal_rolls_back_the_earlier_root_fields(self, kirak):
        await _block(kirak, "spam")
        kirak.on("notes").hook("before_create")(_refuse_blocked_slugs(kirak))
        with pytest.raises(ValidationError):
            await _graphql(kirak, 'mutation { a: createNotes(input: { slug: "fine" }) { id } '
                                  'b: createNotes(input: { slug: "spam" }) { id } }')
        assert await _slugs(kirak) == []

    async def test_a_before_delete_that_raises_refuses_the_mutation(self, kirak):
        with as_system():
            created = await kirak.create("notes", {"slug": "a"})

        async def keep(payload):
            raise ValidationError("Notes are kept")

        kirak.on("notes").hook("before_delete")(keep)
        with pytest.raises(ValidationError):
            await _graphql(kirak, f'mutation {{ deleteNotes(ids: [{created["data"]["id"]}]) }}')
        assert await _slugs(kirak) == ["a"]

    async def test_a_before_fetch_that_raises_refuses_the_query(self, kirak):
        async def no_tenant(payload):
            raise ValidationError("No tenant")

        kirak.on("notes").hook("before_fetch")(no_tenant)
        with pytest.raises(ValidationError, match="No tenant"):
            await _graphql(kirak, "{ notes { id } }")

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""GraphQL on a database without transactions (tests/no_transaction_db.py). A mutation document with
several root fields runs them in one transaction elsewhere; here there is none, so it is refused with
a 400 that says why, before anything is written. One root field per mutation works."""
from __future__ import annotations

import pytest

from kirak.cli.ddl import generate_create_table
from kirak.core.context import as_system
from kirak.core.engine import CrudEngine
from kirak.core.exceptions import ValidationError
from tests import no_transaction_db

ACCESS = {op: [{"role": "system"}] for op in ("fetch", "search", "create", "update", "delete", "destroy")}
MODELS = {"post": {"table": "post", "access": ACCESS, "schema": {"title": {"type": "string"}}}}


@pytest.fixture
async def engine(tmp_path, monkeypatch):
    db = no_transaction_db.driver(tmp_path / "db.sqlite")
    await db.connect()
    async with db.acquire() as conn:
        for statement in generate_create_table("post", MODELS["post"], "sqlite").split(";\n"):
            await conn.execute(statement)
    yield CrudEngine(models=MODELS, db_pool=db, auth=None)
    await db.disconnect()


async def _graphql(engine, query):
    with as_system():
        return await engine.graphql({"query": query})


async def _titles(engine):
    async with engine.db.acquire() as conn:
        cur = await conn.execute("SELECT title FROM post ORDER BY id")
        return [row["title"] for row in await cur.fetchall()]


async def test_one_mutation_root_field_runs(engine):
    result = await _graphql(engine, 'mutation { createPost(input: { title: "alpha" }) }')
    assert result["status"] == "success"
    assert await _titles(engine) == ["alpha"]


async def test_several_mutation_root_fields_are_refused_before_any_write(engine):
    query = 'mutation { a: createPost(input: { title: "alpha" }) b: createPost(input: { title: "beta" }) }'
    with pytest.raises(ValidationError, match="one root field") as ei:
        await _graphql(engine, query)
    assert ei.value.status_code == 400
    assert await _titles(engine) == []


async def test_several_query_root_fields_still_run(engine):
    await _graphql(engine, 'mutation { createPost(input: { title: "alpha" }) }')
    result = await _graphql(engine, "{ a: post { title } b: post { title } }")
    assert result["status"] == "success"

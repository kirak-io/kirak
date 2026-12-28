# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Unique fields on live MySQL, PostgreSQL and SQLite: create and update send no read
before the write; the database's UNIQUE constraint refuses a duplicate, and the 400 names the
field and value. Tables come from the same DDL generator as `kirak db`.

Requires KIRAK_INTEGRATION=1 and tests/docker-compose.yml; skipped otherwise.
"""
from __future__ import annotations

import os

import pytest
import pytest_asyncio

from kirak.cli.ddl import generate_create_table
from kirak.core.exceptions import ValidationError
from kirak.core.operations.create import _create
from kirak.core.operations.update import _update
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

MODEL = {
    "table": "uq_members", "id_type": "integer",
    "soft_delete": True,
    "schema": {
        "email": {"type": "string", "unique": True, "label": "Email", "max_length": 100},
        "handle": {"type": "string", "unique": True, "max_length": 50},
        "name": {"type": "string", "max_length": 50},
        "org": {"type": "integer", "label": "Org"},
    },
    "indexes": [{"columns": ["org", "name"], "unique": True}],
    "access": {op: [{"role": "admin"}] for op in ("create", "update", "fetch")},
}
ADMIN = {"role": "admin", "user_id": 1, "id": 1}
DUPLICATE = "Validation failed for Email: Email 'a@x.io' already exists"


async def _sql(db, statement):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement)


@pytest_asyncio.fixture(params=ENGINES)
async def engine(request, tmp_path_factory):
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine

    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory))
    await db.connect()
    await _sql(db, "DROP TABLE IF EXISTS uq_members")
    for statement in generate_create_table("uq_members", MODEL, request.param).split(";\n"):
        await _sql(db, statement)
    yield CrudEngine(models={"uq_members": MODEL}, db_pool=db, auth=None)
    await _sql(db, "DROP TABLE IF EXISTS uq_members")
    await db.disconnect()


async def _add(engine, email, handle):
    result = await _create(engine, "uq_members", {"data": {"email": email, "handle": handle}}, ADMIN)
    return result["data"]["id"]


async def test_a_duplicate_create_names_the_field(engine):
    await _add(engine, "a@x.io", "a")
    with pytest.raises(ValidationError) as exc_info:
        await _add(engine, "a@x.io", "b")
    assert exc_info.value.message == DUPLICATE


async def test_an_unlabelled_field_uses_its_name(engine):
    await _add(engine, "a@x.io", "a")
    with pytest.raises(ValidationError) as exc_info:
        await _add(engine, "b@x.io", "a")
    assert exc_info.value.message == "Validation failed for handle: handle 'a' already exists"


async def test_an_update_to_a_taken_value_names_the_field(engine):
    await _add(engine, "a@x.io", "a")
    other = await _add(engine, "b@x.io", "b")
    with pytest.raises(ValidationError) as exc_info:
        await _update(engine, "uq_members", {"data": {"email": "a@x.io"}, "where": {"id": other}}, ADMIN)
    assert exc_info.value.message == DUPLICATE


async def test_an_update_keeping_its_own_value_is_allowed(engine):
    row = await _add(engine, "a@x.io", "a")
    result = await _update(engine, "uq_members", {"data": {"email": "a@x.io", "name": "A"}, "where": {"id": row}}, ADMIN)
    assert result["data"]["updated_count"] == 1


async def test_a_soft_deleted_rows_value_is_still_taken(engine):
    """The UNIQUE index covers soft-deleted rows; the error now says which field."""
    row = await _add(engine, "a@x.io", "a")
    await _sql(engine.db, f"UPDATE uq_members SET deleted_at = CURRENT_TIMESTAMP WHERE id = {int(row)}")
    with pytest.raises(ValidationError) as exc_info:
        await _add(engine, "a@x.io", "c")
    assert exc_info.value.message == DUPLICATE


async def test_a_duplicate_on_a_composite_unique_index_names_its_columns(engine):
    """The index's columns and values, not the generic constraint message."""
    team = {"email": "a@x.io", "handle": "a", "org": 7, "name": "Ops"}
    await _create(engine, "uq_members", {"data": team}, ADMIN)
    await _create(engine, "uq_members", {"data": {**team, "email": "b@x.io", "handle": "b", "org": 8}}, ADMIN)
    with pytest.raises(ValidationError) as exc_info:
        await _create(engine, "uq_members", {"data": {**team, "email": "c@x.io", "handle": "c"}}, ADMIN)
    assert exc_info.value.message == (
        "Validation failed for Org, name: the combination Org '7', name 'Ops' already exists")


async def _joined_add(engine, email, handle):
    """A create as CrudEngine dispatches it: inside a transaction() block it joins the block."""
    await engine.operations["_create"](engine, "uq_members", {"data": {"email": email, "handle": handle}}, ADMIN)


async def test_after_a_duplicate_only_postgres_refuses_more_writes_in_the_transaction(engine, request):
    """The trade-off of leaving uniqueness to the database (docs/guides/graphql.md)."""
    from kirak.core.exceptions import KirakException
    from kirak.core.utils.db_conn import transaction

    await _add(engine, "a@x.io", "a")
    postgres = request.node.callspec.params["engine"] == "postgres"
    with pytest.raises(ValidationError):
        async with transaction(engine.db):
            with pytest.raises(ValidationError):
                await _joined_add(engine, "a@x.io", "b")
            if postgres:
                with pytest.raises(KirakException):
                    await _joined_add(engine, "c@x.io", "c")
            else:
                await _joined_add(engine, "c@x.io", "c")
            raise ValidationError("roll back")

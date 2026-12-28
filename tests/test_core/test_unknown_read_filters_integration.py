# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Reads refuse a filter key that is not a field, on every database: a typo such as
`statuss=open` used to be dropped, so the read returned rows the caller meant to filter out.

SQLite runs without a server; MySQL and PostgreSQL need KIRAK_INTEGRATION=1 and
tests/docker-compose.yml."""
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
_ALL = [{"role": "*"}]
_MODELS = {
    "uf_tasks": {
        "table": "uf_tasks",
        "schema": {"name": {"type": "string", "searchable": True}, "status": {"type": "string"}},
        "access": {"fetch": _ALL, "search": _ALL, "count": _ALL, "exists": _ALL, "create": [{"role": "admin"}]},
    },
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

    drop = "DROP TABLE IF EXISTS uf_tasks"
    await execute(drop, generate_create_table("uf_tasks", _MODELS["uf_tasks"], request.param))
    crud = CrudEngine(models=_MODELS, db_pool=db, auth=None)
    set_user_context(_ADMIN)
    for name, status in (("ink open", "open"), ("ink done", "done")):
        await crud.create("uf_tasks", {"name": name, "status": status})
    try:
        yield crud
    finally:
        await execute(drop)
        await db.disconnect()


@pytest.mark.parametrize("operation", ["fetch", "search", "count", "exists"])
async def test_an_unknown_filter_key_is_refused(engine, operation):
    with pytest.raises(ValidationError, match="statuss"):
        args = ("ink", {"statuss": "open"}) if operation == "search" else ({"statuss": "open"},)
        await getattr(engine, operation)("uf_tasks", *args)


async def test_fetch_with_an_operator_suffix_still_filters(engine):
    rows = (await engine.fetch("uf_tasks", {"status__in": "open"}))["data"]
    assert [row["name"] for row in rows] == ["ink open"]


async def test_search_filters_on_a_field_left_out_of_select(engine):
    rows = (await engine.search("uf_tasks", "ink", {"status": "open"}, select="name"))["data"]
    assert [row["name"] for row in rows] == ["ink open"]

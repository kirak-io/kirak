# SPDX-License-Identifier: Apache-2.0
"""GraphQL min / max on a uuid field answer on every database.

PostgreSQL has no max(uuid), so `max { id }` on a model with UUIDv7 ids (the default) failed
there. A uuid is compared as text: a UUIDv7 in text sorts by creation time, so `max { id }`
is the newest row's id on PostgreSQL, MySQL and SQLite alike.

Requires ``KIRAK_INTEGRATION=1`` and live MySQL + Postgres (``tests/docker-compose.yml``); SQLite is a temporary file.
"""
from __future__ import annotations

import os

import pytest
import pytest_asyncio

from kirak.cli.ddl import generate_create_table
from kirak.core.context import set_user_context
from kirak.core.database.factory import create_database_driver
from kirak.core.engine import CrudEngine
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

_ADMIN = {"id": 99, "user_id": 99, "role": "admin", "token": None}
_TABLE = "uuid_minmax_items"
MODELS = {
    _TABLE: {
        "table": _TABLE,
        "schema": {
            "name": {"type": "string"},
            "ref": {"type": "uuid"},
        },
        "access": {"fetch": [{"role": "admin"}], "search": [{"role": "admin"}], "create": [{"role": "*"}]},
    },
}
_REFS = ["0190a000-0000-7000-8000-000000000002", "0190a000-0000-7000-8000-000000000009",
         "0190a000-0000-7000-8000-000000000005"]


@pytest_asyncio.fixture(params=ENGINES)
async def engine(request, tmp_path_factory):
    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory))
    await db.connect()

    async def execute(*statements):
        async with db.acquire() as conn:
            async with conn.cursor() as cur:
                for statement in statements:
                    await cur.execute(statement)

    drop = f"DROP TABLE IF EXISTS {_TABLE}"
    await execute(drop, generate_create_table(_TABLE, MODELS[_TABLE], request.param))
    crud = CrudEngine(models=MODELS, db_pool=db, auth=None)
    set_user_context(_ADMIN)
    ids = []
    for index, ref in enumerate(_REFS):
        created = await crud.create(_TABLE, {"name": f"item {index}", "ref": ref})
        ids.append(str(created["data"]["id"]))
    try:
        yield crud, ids
    finally:
        await execute(drop)
        await db.disconnect()


async def _aggregate(crud, selection):
    set_user_context(_ADMIN)
    result = await crud.graphql({"query": f"{{ {_TABLE}_aggregate {{ {selection} }} }}"})
    assert "errors" not in result, result
    return result["data"][f"{_TABLE}_aggregate"]


async def test_max_id_is_the_newest_row_and_min_the_oldest(engine):
    crud, ids = engine
    data = await _aggregate(crud, "min { id } max { id }")
    assert str(data["min_id"]).lower() == ids[0].lower()
    assert str(data["max_id"]).lower() == ids[-1].lower()


async def test_min_and_max_of_a_uuid_field(engine):
    crud, _ = engine
    data = await _aggregate(crud, "count min { ref } max { ref }")
    assert data["count"] == 3
    assert str(data["min_ref"]).lower() == _REFS[0]
    assert str(data["max_ref"]).lower() == _REFS[1]

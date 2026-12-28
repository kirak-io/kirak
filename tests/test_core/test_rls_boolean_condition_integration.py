# SPDX-License-Identifier: Apache-2.0
"""A row condition comparing a boolean field with TRUE/FALSE (the fix's
recommended form, now accepted by the grammar) must run correctly on every engine --
unlike the old docs example (`is_active = 1`), which 500s on PostgreSQL ("operator
does not exist: boolean = integer") because MySQL and SQLite store a boolean as an
integer and accept it, but PostgreSQL has a real boolean type with no such operator.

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

_ADMIN = {"id": 99, "role": "admin", "token": None}
_USER = {"id": 1, "role": "user", "token": None}

MODELS = {
    "lt246_flags": {
        "table": "lt246_flags",
        "schema": {"name": {"type": "string"}, "is_active": {"type": "boolean"}},
        "access": {
            "fetch": [{"role": "user", "condition": "is_active = TRUE"}, {"role": "admin"}],
            "create": [{"role": "admin"}],
        },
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

    drops = [f"DROP TABLE IF EXISTS {name}" for name in MODELS]
    await execute(*drops, *(generate_create_table(name, config, request.param) for name, config in MODELS.items()))
    crud = CrudEngine(models=MODELS, db_pool=db, auth=None)
    set_user_context(_ADMIN)
    await crud.create("lt246_flags", {"name": "on", "is_active": True})
    await crud.create("lt246_flags", {"name": "off", "is_active": False})
    try:
        yield crud
    finally:
        await execute(*drops)
        await db.disconnect()


async def test_true_false_row_condition_runs_on_every_engine(engine):
    # Before this fix, the grammar did not even accept TRUE/FALSE; the only way to
    # express this was "is_active = 1", which this condition replaces -- and that form
    # 500s on PostgreSQL specifically. TRUE/FALSE must filter correctly everywhere.
    set_user_context(_USER)
    result = await engine.fetch("lt246_flags")
    assert [row["name"] for row in result["data"]] == ["on"]

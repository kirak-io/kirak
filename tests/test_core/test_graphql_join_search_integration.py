# SPDX-License-Identifier: Apache-2.0
"""A GraphQL query that selects a relationship runs on the join path, which ignored
`search:` (every readable row came back) and always applied the search rule's row condition:
a role with a fetch rule and no search rule got no row condition at all.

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
from kirak.core.exceptions import KirakException
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

_OWNER, _OTHER = 1, 2
_USER = {"id": _OWNER, "user_id": _OWNER, "role": "user", "token": None}
_ADMIN = {"id": 99, "user_id": 99, "role": "admin", "token": None}
_OWN = [{"role": "user", "condition": "owner_id = {user_id}"}, {"role": "admin"}]
_ALL = [{"role": "*"}]
_OWNER_FIELD = {"type": "integer", "foreign_key": True, "relationship": {"model": "lt22_people", "foreign_key": "id"}}
MODELS = {
    "lt22_people": {
        "table": "lt22_people", "id_type": "integer", "schema": {"name": {"type": "string"}},
        "access": {"fetch": _ALL, "search": _ALL, "create": _ALL},
    },
    "lt22_notes": {
        "table": "lt22_notes", "id_type": "integer",
        "schema": {"body": {"type": "string", "searchable": True}, "owner_id": _OWNER_FIELD},
        "access": {"fetch": _OWN, "search": _OWN, "create": _ALL},
    },
    # A user may fetch their own rows and has no search rule.
    "lt22_private": {
        "table": "lt22_private", "id_type": "integer",
        "schema": {"body": {"type": "string", "searchable": True}, "owner_id": _OWNER_FIELD},
        "access": {"fetch": _OWN, "search": [{"role": "admin"}], "create": _ALL},
    },
}
_NOTES = [("tag one", _OWNER), ("plain", _OWNER), ("tag two", _OTHER), ("other", _OTHER)]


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
    for person in ("Ann", "Bob"):
        await crud.create("lt22_people", {"name": person})
    for model in ("lt22_notes", "lt22_private"):
        for body, owner in _NOTES:
            await crud.create(model, {"body": body, "owner_id": owner})
    try:
        yield crud
    finally:
        await execute(*drops)
        await db.disconnect()


async def _bodies(engine, user, query):
    set_user_context(user)
    result = await engine.graphql({"query": query})
    assert "errors" not in result, result
    rows = next(iter(result["data"].values()))
    return sorted(row["body"] for row in rows)


@pytest.mark.parametrize("join", ["", " owner_id { name }"])
async def test_search_with_and_without_a_relationship_finds_the_same_rows(engine, join):
    query = f'{{ lt22_notes(search: "tag") {{ body{join} }} }}'
    assert await _bodies(engine, _ADMIN, query) == ["tag one", "tag two"]


async def test_search_on_the_join_path_keeps_the_row_condition(engine):
    query = '{ lt22_notes(search: "TAG") { body owner_id { name } } }'
    assert await _bodies(engine, _USER, query) == ["tag one"]


async def test_search_on_the_join_path_combines_with_field_filters(engine):
    query = '{ lt22_notes(search: "tag", owner_id: 2) { body owner_id { name } } }'
    assert await _bodies(engine, _ADMIN, query) == ["tag two"]


async def test_the_joined_rows_carry_the_related_record(engine):
    set_user_context(_ADMIN)
    result = await engine.graphql({"query": '{ lt22_notes(search: "one") { body owner_id { name } } }'})
    assert result["data"]["lt22_notes"] == [{"body": "tag one", "owner_id": {"name": "Ann"}}]


async def test_a_fetch_on_the_join_path_uses_the_fetch_row_condition(engine):
    # The user has no search rule on lt22_private: the join path took the search rule's
    # (missing) condition and returned every user's rows.
    query = "{ lt22_private { body owner_id { name } } }"
    assert await _bodies(engine, _USER, query) == ["plain", "tag one"]


async def test_a_search_without_a_search_rule_is_refused_on_the_join_path(engine):
    set_user_context(_USER)
    with pytest.raises(KirakException) as exc:
        await engine.graphql({"query": '{ lt22_private(search: "tag") { body owner_id { name } } }'})
    assert exc.value.status_code == 403

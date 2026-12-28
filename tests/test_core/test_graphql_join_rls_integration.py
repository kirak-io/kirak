# SPDX-License-Identifier: Apache-2.0
"""A GraphQL relationship join read the joined table's columns and rows
without checking the joined model's own access policy at all -- only access.fields (which
column names are visible), never its "fetch" rule (which ROWS are visible). A public/shared
read rule on the main model let every caller read every row of whatever it pointed at.
Also covered: the main model's own row condition was never
qualified with its table alias, so it clashed with an identically named column on the
joined table (ambiguous column, 500) once relationship RLS added more same-named columns
to the query.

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

_ANN, _BOB = 1, 2
_GUEST = {"id": None, "user_id": None, "role": "guest", "token": None}
_ANN_USER = {"id": _ANN, "user_id": _ANN, "role": "user", "token": None}
_BOB_USER = {"id": _BOB, "user_id": _BOB, "role": "user", "token": None}
_ADMIN = {"id": 99, "user_id": 99, "role": "admin", "token": None}

_PUBLIC = [{"role": "*"}]
_OWN_ROW_BY_ID = [{"role": "user", "condition": "id = {user_id}"}, {"role": "admin"}]
_OWN_ROW_BY_USER_ID = [{"role": "user", "condition": "user_id = {user_id}"}, {"role": "admin"}]

# lt243_posts is public-read and points at lt243_users, whose own fetch rule
# restricts each user to their own row. Before the fix, that restriction never reached
# the join -- a guest or another user could read any post author's private email.
_LT243_MODELS = {
    "lt243_users": {
        "table": "lt243_users", "id_type": "integer",
        "schema": {"email": {"type": "string"}},
        "access": {"fetch": _OWN_ROW_BY_ID, "create": [{"role": "admin"}]},
    },
    "lt243_posts": {
        "table": "lt243_posts", "id_type": "integer",
        "schema": {
            "title": {"type": "string"},
            "user_id": {
                "type": "integer", "foreign_key": True,
                "relationship": {"model": "lt243_users", "foreign_key": "id"},
            },
        },
        "access": {"fetch": _PUBLIC, "create": [{"role": "admin"}]},
    },
}

# lt244_comments' row condition is on "user_id", a column lt244_posts (the
# joined table) also happens to have. Before the fix the condition was emitted
# unqualified ("user_id" = ?), which is ambiguous once both tables are in the FROM
# clause -- a 500 on every engine, not just a wrong result.
_LT244_MODELS = {
    "lt244_posts": {
        "table": "lt244_posts", "id_type": "integer",
        "schema": {"title": {"type": "string"}, "user_id": {"type": "integer"}},
        "access": {"fetch": _PUBLIC, "create": [{"role": "admin"}]},
    },
    "lt244_comments": {
        "table": "lt244_comments", "id_type": "integer",
        "schema": {
            "body": {"type": "string"},
            "user_id": {"type": "integer"},
            "post_id": {
                "type": "integer", "foreign_key": True,
                "relationship": {"model": "lt244_posts", "foreign_key": "id"},
            },
        },
        "access": {"fetch": _OWN_ROW_BY_USER_ID, "create": [{"role": "admin"}]},
    },
}


async def _make_engine(db_engine, tmp_path_factory, models):
    db = create_database_driver(db_engine, connect_config(db_engine, tmp_path_factory))
    await db.connect()

    async def execute(*statements):
        async with db.acquire() as conn:
            async with conn.cursor() as cur:
                for statement in statements:
                    await cur.execute(statement)

    drops = [f"DROP TABLE IF EXISTS {name}" for name in models]
    await execute(*drops, *(generate_create_table(name, config, db_engine) for name, config in models.items()))
    return CrudEngine(models=models, db_pool=db, auth=None), execute, drops


@pytest_asyncio.fixture(params=ENGINES)
async def lt243_engine(request, tmp_path_factory):
    crud, execute, drops = await _make_engine(request.param, tmp_path_factory, _LT243_MODELS)
    set_user_context(_ADMIN)
    await crud.create("lt243_users", {"email": "ann@example.com"})  # id 1
    await crud.create("lt243_users", {"email": "bob@example.com"})  # id 2
    await crud.create("lt243_posts", {"title": "Ann's post", "user_id": _ANN})
    await crud.create("lt243_posts", {"title": "Bob's post", "user_id": _BOB})
    try:
        yield crud
    finally:
        await execute(*drops)
        await crud.db.disconnect()


@pytest_asyncio.fixture(params=ENGINES)
async def lt244_engine(request, tmp_path_factory):
    crud, execute, drops = await _make_engine(request.param, tmp_path_factory, _LT244_MODELS)
    set_user_context(_ADMIN)
    await crud.create("lt244_posts", {"title": "shared post", "user_id": 777})  # id 1
    await crud.create("lt244_comments", {"body": "ann's comment", "user_id": _ANN, "post_id": 1})
    await crud.create("lt244_comments", {"body": "bob's comment", "user_id": _BOB, "post_id": 1})
    try:
        yield crud
    finally:
        await execute(*drops)
        await crud.db.disconnect()


async def _query(engine, user, query):
    set_user_context(user)
    result = await engine.graphql({"query": query})
    assert "errors" not in result, result
    return next(iter(result["data"].values()))


# ---------------------------------------------------------------------------
# The joined model's own row condition must gate the join
# ---------------------------------------------------------------------------

async def test_guest_gets_titles_but_no_emails_through_the_join(lt243_engine):
    # lt243_users has no rule at all for "guest" -- the relationship is dropped from the
    # SQL entirely (no join, no columns selected for it), same as a field access.fields
    # already drops silently: "user_id" falls back to the plain foreign-key scalar
    # instead of the requested { email } object, so no email reaches the response.
    rows = await _query(lt243_engine, _GUEST, "{ lt243_posts { title user_id { email } } }")
    assert sorted(r["title"] for r in rows) == ["Ann's post", "Bob's post"]
    assert all(not isinstance(r.get("user_id"), dict) for r in rows)


async def test_user_sees_only_their_own_email_through_the_join(lt243_engine):
    # Ann may fetch lt243_users rows where id = {user_id} (her own id). Bob's row fails
    # that condition in the join's ON clause, so her LEFT JOIN result for his post keeps
    # the post but nulls out the joined user -- not a dropped row, not his email.
    rows = await _query(lt243_engine, _ANN_USER, "{ lt243_posts { title user_id { email } } }")
    by_title = {r["title"]: r.get("user_id") for r in rows}
    assert by_title["Ann's post"] == {"email": "ann@example.com"}
    assert by_title["Bob's post"] is None


async def test_admin_sees_every_email_through_the_join(lt243_engine):
    rows = await _query(lt243_engine, _ADMIN, "{ lt243_posts { title user_id { email } } }")
    by_title = {r["title"]: r.get("user_id") for r in rows}
    assert by_title["Ann's post"] == {"email": "ann@example.com"}
    assert by_title["Bob's post"] == {"email": "bob@example.com"}


# ---------------------------------------------------------------------------
# The main model's row condition must be qualified, even with a join present
# ---------------------------------------------------------------------------

async def test_own_row_condition_survives_a_same_named_column_on_the_joined_table(lt244_engine):
    # Before the fix this was a 500 (ambiguous column "user_id") on every engine, since
    # both lt244_comments and the joined lt244_posts have a "user_id" column.
    rows = await _query(lt244_engine, _ANN_USER, "{ lt244_comments { body post_id { title } } }")
    assert [r["body"] for r in rows] == ["ann's comment"]
    assert rows[0]["post_id"] == {"title": "shared post"}


async def test_admin_sees_every_comment_with_the_join_intact(lt244_engine):
    rows = await _query(lt244_engine, _ADMIN, "{ lt244_comments { body post_id { title } } }")
    assert sorted(r["body"] for r in rows) == ["ann's comment", "bob's comment"]
    assert all(r["post_id"] == {"title": "shared post"} for r in rows)


# ---------------------------------------------------------------------------
# A soft-deleted related row is hidden from the join, as it is from fetch
# ---------------------------------------------------------------------------

_LT454_MODELS = {
    "lt454_customers": {
        "table": "lt454_customers", "id_type": "integer", "soft_delete": True,
        "schema": {"email": {"type": "string"}},
        "access": {"fetch": _PUBLIC, "create": [{"role": "admin"}], "delete": [{"role": "admin"}]},
    },
    "lt454_orders": {
        "table": "lt454_orders", "id_type": "integer",
        "schema": {
            "title": {"type": "string"},
            "customer_id": {
                "type": "integer", "foreign_key": True,
                "relationship": {"model": "lt454_customers", "foreign_key": "id"},
            },
        },
        "access": {"fetch": _PUBLIC, "create": [{"role": "admin"}]},
    },
}


@pytest_asyncio.fixture(params=ENGINES)
async def lt454_engine(request, tmp_path_factory):
    crud, execute, drops = await _make_engine(request.param, tmp_path_factory, _LT454_MODELS)
    set_user_context(_ADMIN)
    await crud.create("lt454_customers", {"email": "live@example.com"})  # id 1
    await crud.create("lt454_customers", {"email": "closed@example.com"})  # id 2
    await crud.create("lt454_orders", {"title": "live", "customer_id": 1})
    await crud.create("lt454_orders", {"title": "closed", "customer_id": 2})
    await crud.delete("lt454_customers", {"id": 2})
    try:
        yield crud
    finally:
        await execute(*drops)
        await crud.db.disconnect()


@pytest.mark.parametrize("caller", [_GUEST, _ADMIN])
async def test_a_soft_deleted_related_row_is_null_and_its_parent_stays(lt454_engine, caller):
    rows = await _query(lt454_engine, caller, "{ lt454_orders { title customer_id { email } } }")
    assert {r["title"]: r["customer_id"] for r in rows} == {"live": {"email": "live@example.com"}, "closed": None}

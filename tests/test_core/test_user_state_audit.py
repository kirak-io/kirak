# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A CRUD update that changes a user's role or active flag writes an audit event with the
users it changed. Runs on a real SQLite database; with KIRAK_INTEGRATION=1 on MySQL and
PostgreSQL too (tests/docker-compose.yml)."""
from __future__ import annotations

import json
import os

import pytest
import pytest_asyncio

from kirak.cli.ddl import generate_create_table
from kirak.core.context import set_user_context
from kirak.core.database.factory import create_database_driver
from kirak.core.engine import CrudEngine
from kirak.core.utils.db_conn import transaction
from tests.db_engines import ENGINES, connect_config

USERS = {
    "table": "users",
    "schema": {"email": {"type": "string", "unique": True, "max_length": 100},
               "role": {"type": "string", "max_length": 20},
               "is_active": {"type": "boolean"}},
    "access": {"create": [{"role": "*"}], "update": [{"role": "*"}], "fetch": [{"role": "*"}]},
}
ADMIN = {"role": "admin", "user_id": 1, "id": 1, "token": None}
SYSTEM = {"role": "system", "user_id": None, "token": None}


async def _sql(db, statement):
    async with db.acquire() as conn, conn.cursor() as cur:
        await cur.execute(statement)


@pytest_asyncio.fixture(params=ENGINES if os.getenv("KIRAK_INTEGRATION") else ("sqlite",))
async def engine(request, tmp_path_factory):
    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory))
    await db.connect()
    await _sql(db, "DROP TABLE IF EXISTS users")
    dialect = "postgresql" if request.param == "postgres" else request.param
    for statement in generate_create_table("users", USERS, dialect).split(";\n"):
        await _sql(db, statement)
    yield CrudEngine(models={"users": USERS}, db_pool=db, auth=None)
    await _sql(db, "DROP TABLE IF EXISTS users")
    await db.disconnect()


async def _user(engine, email, role="user", is_active=True):
    set_user_context({"role": "system", "user_id": None, "token": None})
    try:
        result = await engine.create("users", {"email": email, "role": role, "is_active": is_active})
    finally:
        set_user_context(None)
    return result["data"]["id"]


def _as(user):
    set_user_context(user)


def _events(audit_events, event_type):
    return [(e["actor_id"], json.loads(e["metadata"])) for e in audit_events if e["event_type"] == event_type]


@pytest.fixture(autouse=True)
def _reset_context():
    yield
    set_user_context(None)


class TestRoleChanges:
    async def test_a_role_change_is_audited_with_the_user_and_the_new_role(self, engine, audit_events):
        alice = await _user(engine, "alice@x.io")
        _as(ADMIN)
        await engine.update("users", {"email": "alice@x.io"}, {"role": "admin"})
        assert _events(audit_events, "auth.role_changed") == [
            ("1", {"role": "admin", "user_ids": [alice], "complete": True}),
        ]

    async def test_setting_the_same_role_is_not_audited(self, engine, audit_events):
        await _user(engine, "bob@x.io", role="user")
        _as(ADMIN)
        await engine.update("users", {"email": "bob@x.io"}, {"role": "user"})
        assert _events(audit_events, "auth.role_changed") == []

    async def test_a_bulk_update_groups_the_users_by_their_new_role(self, engine, audit_events):
        carol = await _user(engine, "carol@x.io", role="user")
        dave = await _user(engine, "dave@x.io", role="user")
        _as(ADMIN)
        await engine.update("users", data=[{"id": carol, "role": "admin"}, {"id": dave, "role": "user"}])
        assert _events(audit_events, "auth.role_changed") == [
            ("1", {"role": "admin", "user_ids": [carol], "complete": True}),
        ]


class TestActiveStateChanges:
    async def test_deactivating_a_user_is_audited(self, engine, audit_events):
        erin = await _user(engine, "erin@x.io")
        _as(ADMIN)
        await engine.update("users", {"email": "erin@x.io"}, {"is_active": False})
        assert _events(audit_events, "auth.account_activation_changed") == [
            ("1", {"is_active": False, "user_ids": [erin], "complete": True}),
        ]

    async def test_a_write_to_other_fields_is_not_audited(self, engine, audit_events):
        await _user(engine, "frank@x.io")
        _as(ADMIN)
        await engine.update("users", {"email": "frank@x.io"}, {"email": "frank2@x.io"})
        assert audit_events == []


class TestInsideATransaction:
    """The read before the write runs on the transaction's connection: a second facade read
    would be refused as concurrent use, and would not see the block's own rows."""

    async def test_a_role_change_in_a_transaction_is_written_and_audited(self, engine, audit_events):
        gina = await _user(engine, "gina@x.io")
        _as(ADMIN)
        async with transaction(engine.db):
            await engine.update("users", {"id": gina}, {"role": "seller"})
        assert await _role(engine, gina) == "seller"
        assert _events(audit_events, "auth.role_changed") == [
            ("1", {"role": "seller", "user_ids": [gina], "complete": True}),
        ]

    async def test_a_role_change_rolls_back_with_the_block(self, engine, audit_events):
        hal = await _user(engine, "hal@x.io")
        _as(ADMIN)
        with pytest.raises(RuntimeError):
            async with transaction(engine.db):
                await engine.update("users", {"id": hal}, {"role": "seller"})
                raise RuntimeError("later step failed")
        assert await _role(engine, hal) == "user"

    async def test_a_user_created_in_the_block_is_audited(self, engine, audit_events):
        _as(SYSTEM)
        async with transaction(engine.db):
            ivy = (await engine.create("users", {"email": "ivy@x.io", "role": "user", "is_active": True}))["data"]["id"]
            await engine.update("users", {"id": ivy}, {"role": "seller"})
        assert _events(audit_events, "auth.role_changed") == [
            (None, {"role": "seller", "user_ids": [ivy], "complete": True}),
        ]


async def _role(engine, user_id):
    _as(SYSTEM)
    rows = (await engine.fetch("users", {"id": user_id}))["data"]
    return rows[0]["role"]

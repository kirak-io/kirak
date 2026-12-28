# SPDX-License-Identifier: Apache-2.0
"""A create rule's owner field ("user_id = {user_id}") gives the row its content: a model whose
other fields are all set by the app (a balance, a cart, a subscription record) is created
with no data from the caller. A create with no data and no owner field is still refused, and
so is one whose every sent field is one the caller may not write. On a real database (SQLite).

Regression: a buyer's order and a member's
subscription record could never be created ("No writable fields for role user")."""
import pytest

from kirak.core.context import as_system, user_context
from kirak.core.exceptions import KirakException
from tests.db_engines import sqlite_engine

_SERVER_SET = {"write": ["admin", "system"]}
MODELS = {
    "wallets": {
        "table": "wallets",
        "schema": {
            "user_id": {"type": "integer", "required": True},
            "credits": {"type": "integer", "required": True, "default": 0},
            "status": {"type": "string", "default": "inactive"},
        },
        "access": {
            "fetch": [{"role": "system"}, {"role": "user", "condition": "user_id = {user_id}"}],
            "create": [{"role": "system"}, {"role": "user", "condition": "user_id = {user_id}"}],
            "fields": {"user_id": {"write": []}, "credits": _SERVER_SET, "status": _SERVER_SET},
        },
    },
    "notes": {
        "table": "notes",
        "schema": {"status": {"type": "string", "default": "new"}},
        "access": {"fetch": [{"role": "user"}], "create": [{"role": "user"}],
                   "fields": {"status": _SERVER_SET}},
    },
}
USER = {"user_id": 7, "role": "user", "token": None}


@pytest.fixture
async def kirak(tmp_path):
    engine = await sqlite_engine(tmp_path / "kirak.db", MODELS)
    yield engine
    await engine.db.disconnect()


async def test_the_owner_creates_a_row_whose_other_fields_the_app_sets(kirak):
    with user_context(USER):
        created = await kirak.create("wallets", {})
    with as_system():
        row = (await kirak.fetch("wallets", {"id": created["data"]["id"]}))["data"][0]
    assert (row["user_id"], row["credits"], row["status"]) == (7, 0, "inactive")


async def test_a_field_the_owner_may_not_write_is_still_refused(kirak):
    with user_context(USER), pytest.raises(KirakException):
        await kirak.create("wallets", {"credits": 100})


async def test_no_data_and_no_owner_field_is_still_refused(kirak):
    with user_context(USER), pytest.raises(KirakException):
        await kirak.create("notes", {})


async def test_an_empty_bulk_create_creates_nothing(kirak):
    with user_context(USER), pytest.raises(KirakException):
        await kirak.create("wallets", [])

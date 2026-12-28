# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""access.fields.<field>.write_error: a write that sends a field its role may not write is refused
with that message instead of the field being skipped. users.email and users.phone_number use it
so an owner cannot set an address or number on trust (they change through verified flows)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import pytest_asyncio

from kirak.core.context import as_system, user_context
from kirak.core.exceptions import ValidationError
from tests.db_engines import sqlite_engine

AUTH_MODELS = json.loads((Path(__file__).parents[2] / "kirak" / "auth" / "auth_models.json").read_text())
STATUS_ERROR = "The status is set by the reviewer."
NOTES = {
    "table": "notes",
    "schema": {
        "slug": {"type": "string", "unique": True},
        "title": {"type": "string"},
        "status": {"type": "string"},
        "flag": {"type": "string"},
    },
    "access": {
        "fetch": [{"role": "*"}], "create": [{"role": "*"}], "update": [{"role": "*"}],
        "upsert": [{"role": "*"}],
        "fields": {
            "status": {"read": ["*"], "write": ["admin"], "write_error": STATUS_ERROR},
            "flag": {"read": ["*"], "write": ["admin"]},
        },
    },
}


@pytest_asyncio.fixture
async def engine(tmp_path):
    kirak = await sqlite_engine(tmp_path / "db.sqlite", {"users": AUTH_MODELS["users"], "notes": NOTES})
    yield kirak
    await kirak.db.disconnect()


async def _alice(kirak):
    with as_system():
        result = await kirak.create("users", {"email": "alice@x.io", "role": "user", "first_name": "A"})
    return result["data"]["id"]


async def _user_row(kirak, user_id):
    with as_system():
        return (await kirak.fetch("users", {"id": user_id}, limit=1))["data"][0]


def _as(user_id, role="user"):
    return user_context({"user_id": user_id, "role": role, "email": "alice@x.io"})


class TestUsersContactFields:
    async def test_an_owner_changing_the_email_is_refused_and_nothing_is_saved(self, engine):
        alice = await _alice(engine)
        with _as(alice), pytest.raises(ValidationError) as ei:
            await engine.update("users", {"id": alice}, {"first_name": "B", "email": "victim@x.io"})
        assert ei.value.status_code == 400
        assert ei.value.details == {"field": "email"}
        assert "POST /auth/email/change" in ei.value.message
        row = await _user_row(engine, alice)
        assert (row["email"], row["first_name"]) == ("alice@x.io", "A")

    async def test_an_owner_changing_the_phone_number_is_refused(self, engine):
        alice = await _alice(engine)
        with _as(alice), pytest.raises(ValidationError) as ei:
            await engine.update("users", {"id": alice}, {"phone_number": "+14155552671"})
        assert ei.value.details == {"field": "phone_number"}
        assert "/auth/phone/request" in ei.value.message
        assert (await _user_row(engine, alice))["phone_number"] is None

    async def test_other_profile_fields_still_save(self, engine):
        alice = await _alice(engine)
        with _as(alice):
            await engine.update("users", {"id": alice}, {"first_name": "B"})
        assert (await _user_row(engine, alice))["first_name"] == "B"

    async def test_a_locked_field_without_a_message_is_still_skipped(self, engine):
        alice = await _alice(engine)
        with _as(alice):
            await engine.update("users", {"id": alice}, {"first_name": "B", "role": "admin"})
        row = await _user_row(engine, alice)
        assert (row["first_name"], row["role"]) == ("B", "user")

    @pytest.mark.parametrize("role", ["admin", "system"])
    async def test_admin_and_system_set_the_email_directly(self, engine, role):
        alice = await _alice(engine)
        identity = as_system() if role == "system" else _as(999, "admin")
        with identity:
            await engine.update("users", {"id": alice}, {"email": "new@x.io"})
        assert (await _user_row(engine, alice))["email"] == "new@x.io"


class TestOtherWrites:
    """The same rule on create, bulk create, bulk update and upsert of any model."""

    async def test_create_is_refused(self, engine):
        with _as(1), pytest.raises(ValidationError, match=STATUS_ERROR):
            await engine.create("notes", {"title": "t", "status": "done"})

    async def test_bulk_create_fails_the_record(self, engine):
        with _as(1):
            result = await engine.create("notes", [{"title": "ok"}, {"title": "t", "status": "done"}])
        assert [failed["error"] for failed in result["data"]["failed_records"]] == [STATUS_ERROR]

    async def test_bulk_update_fails_the_record(self, engine):
        with as_system():
            created = await engine.create("notes", {"title": "t"})
        with _as(1), pytest.raises(ValidationError) as ei:
            await engine.update("notes", data=[{"id": created["data"]["id"], "status": "done"}])
        assert [failed["error"] for failed in ei.value.details["failed_records"]] == [STATUS_ERROR]

    async def test_upsert_is_refused_on_its_update_columns(self, engine):
        with _as(1), pytest.raises(ValidationError, match=STATUS_ERROR):
            await engine.upsert("notes", {"slug": "a"}, {"title": "t", "status": "done"})

    async def test_a_field_without_a_message_is_skipped_on_create(self, engine):
        with _as(1):
            created = await engine.create("notes", {"title": "t", "flag": "x"})
        with as_system():
            row = (await engine.fetch("notes", {"id": created["data"]["id"]}, limit=1))["data"][0]
        assert row["flag"] is None

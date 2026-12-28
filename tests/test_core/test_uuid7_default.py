# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""UUIDv7 is the default id, Kirak's own tables use it, and UUID values are checked
before they reach the database (PostgreSQL refuses a non-UUID for a UUID column)."""
import uuid

import pytest

from kirak.ai.agent_loop import _users_row_id
from kirak.auth.utils.validation import id_value
from kirak.catalog import specs
from kirak.cli.diff import id_type_refusals
from kirak.core.builtin_models import load_builtin_models
from kirak.core.database.dialects.postgres import PostgresDialect
from kirak.core.exceptions import ValidationError
from kirak.core.utils.ids import is_uuid_id, stored_id_types, with_id_types
from kirak.core.utils.query_builder import coerce_filter_value

ID = "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"
# Internal tables, and tables whose id providers or routes still take as an integer.
INTEGER_TABLES = {"kirak_rate_limits", "auth_token_blacklist", "scheduler_cron_locks"}


@pytest.fixture(scope="module")
def tables():
    return load_builtin_models([module.name for module in specs.MODULES], {})


class TestBuiltinTables:
    def test_only_the_listed_tables_keep_integer_ids(self, tables):
        assert {name for name, config in tables.items() if not is_uuid_id(config)} == INTEGER_TABLES

    def test_every_user_id_column_holds_a_users_id(self, tables):
        assert is_uuid_id(tables["users"])
        user_ids = {name: config["schema"]["user_id"]["type"]
                    for name, config in tables.items() if "user_id" in (config.get("schema") or {})}
        assert user_ids and set(user_ids.values()) == {"uuid"}, user_ids


class TestIdTypeRefusals:
    def test_integer_to_uuid_is_refused(self):
        old = stored_id_types({"posts": {}})
        new = with_id_types({"posts": {}})
        problems = id_type_refusals(old, new)
        assert len(problems) == 1
        assert problems[0].startswith("posts: id_type changed from 'integer' to 'uuid7'")
        assert '"id_type": "integer"' in problems[0] and "kirak db reset" in problems[0]

    @pytest.mark.parametrize("old, new", [("uuid", "uuid7"), ("uuid7", "uuid"), ("integer", "integer")])
    def test_the_same_column_type_is_fine(self, old, new):
        assert id_type_refusals({"posts": {"id_type": old}}, {"posts": {"id_type": new}}) == []

    def test_a_new_model_is_not_a_change(self):
        assert id_type_refusals({}, with_id_types({"posts": {}})) == []


class TestFilterValues:
    def test_a_uuid_id_filter_is_written_in_canonical_form(self):
        assert coerce_filter_value({}, "id", "=", ID.upper()) == ID
        assert coerce_filter_value({}, "id", "IN", f"{ID}, {ID.upper()}") == [ID, ID]

    @pytest.mark.parametrize("value", ["42", "abc", ID[:-1]])
    def test_a_value_that_is_not_a_uuid_is_a_400(self, value):
        with pytest.raises(ValidationError, match="Expected a uuid"):
            coerce_filter_value({}, "id", "=", value)

    def test_a_uuid_field_is_checked_too(self):
        config = {"schema": {"owner_id": {"type": "uuid"}}}
        assert coerce_filter_value(config, "owner_id", "!=", ID) == ID
        with pytest.raises(ValidationError):
            coerce_filter_value(config, "owner_id", "=", "1")

    def test_a_like_pattern_is_left_as_given(self):
        assert coerce_filter_value({}, "id", "LIKE", "0193%") == "0193%"

    def test_an_integer_id_stays_an_integer(self):
        assert coerce_filter_value({"id_type": "integer"}, "id", "=", "7") == 7


class TestPostgresLike:
    @pytest.mark.parametrize("build", ["like_condition", "ilike_condition"])
    def test_the_column_is_compared_as_text(self, build):
        """A UUID column has no LIKE operator of its own."""
        assert getattr(PostgresDialect(), build)('"id"', "$1").startswith('"id"::text ')


class TestIds:
    def test_id_value_is_the_canonical_uuid(self):
        assert id_value(ID.upper(), "user_id") == ID

    @pytest.mark.parametrize("value", [42, "42", "", None])
    def test_id_value_refuses_anything_else(self, value):
        with pytest.raises(ValidationError, match="user_id must be a UUID"):
            id_value(value, "user_id")

    @pytest.mark.parametrize("value, expected", [(ID, ID), ("system", None), (None, None), (7, None)])
    def test_an_approval_keeps_only_a_users_row_id(self, value, expected):
        assert _users_row_id(value) == expected
        assert expected is None or uuid.UUID(expected).version == 7


class TestUpsert:
    MODELS = {"prefs": {"table": "prefs", "schema": {"key": {"type": "string", "unique": True},
                                                       "value": {"type": "string"}},
                        "access": {op: [{"role": "*"}] for op in ("fetch", "create", "update", "upsert")}}}

    async def test_the_insert_case_gets_a_v7_id_the_update_case_keeps_it(self, tmp_path):
        """The upsert inserted no id for a UUID-keyed model, so its insert failed NOT NULL."""
        from kirak.core.context import as_system
        from tests.db_engines import sqlite_engine

        engine = await sqlite_engine(tmp_path / "upsert.db", self.MODELS)
        try:
            with as_system():
                first = (await engine.upsert("prefs", {"key": "theme"}, {"value": "dark"}))["data"]["id"]
                again = (await engine.upsert("prefs", {"key": "theme"}, {"value": "light"}))["data"]["id"]
                rows = (await engine.fetch("prefs"))["data"]
        finally:
            await engine.db.disconnect()
        assert uuid.UUID(first).version == 7 and again == first
        assert [(row["id"], row["value"]) for row in rows] == [(first, "light")]

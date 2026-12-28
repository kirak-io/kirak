# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""id_type "uuid7" gives time-ordered UUIDv7 primary keys (RFC 9562), next to "uuid" (v4) and integer.
"uuid7" is the default, PostgreSQL stores UUIDs as UUID, and stored model sets record id_type."""
import copy
import time
import uuid

import pytest

from kirak.cli.ddl import generate_create_table
from kirak.cli.diff import _STRICT_FIELD_KEYS, _refused_changes, compute_diff
from kirak.core.utils import ids
from kirak.core.utils.ids import id_type_of, is_uuid_id, new_id, stored_id_types, uuid7, with_id_types


def _ms(value: uuid.UUID) -> int:
    return value.int >> 80


class TestGenerator:
    def test_version_variant_and_timestamp(self):
        before = time.time_ns() // 1_000_000
        value = uuid7()
        after = time.time_ns() // 1_000_000
        assert value.version == 7 and value.variant == uuid.RFC_4122
        assert before <= _ms(value) <= after + 1

    def test_ids_from_one_process_increase_strictly(self):
        values = [uuid7() for _ in range(50_000)]
        assert values == sorted(values) and len(set(values)) == len(values)
        assert [str(v) for v in values] == sorted(str(v) for v in values)  # CHAR(36) sorts the same way

    def test_a_millisecond_that_runs_out_moves_on(self, monkeypatch):
        monkeypatch.setattr(ids.time, "time_ns", lambda: 1_700_000_000_000 * 1_000_000)
        values = [uuid7() for _ in range(5000)]  # more than 12 bits of counter in one millisecond
        assert values == sorted(values) and len(set(values)) == 5000
        assert _ms(values[-1]) > 1_700_000_000_000

    def test_the_clock_going_back_keeps_the_order(self, monkeypatch):
        first = uuid7()
        monkeypatch.setattr(ids.time, "time_ns", lambda: (_ms(first) - 5000) * 1_000_000)
        assert uuid7() > first


class TestIdType:
    @pytest.mark.parametrize("id_type, version", [("uuid", 4), ("uuid7", 7)])
    def test_new_id_is_the_kind_the_model_names(self, id_type, version):
        config = {"id_type": id_type}
        assert is_uuid_id(config)
        assert uuid.UUID(new_id(config)).version == version

    def test_a_model_without_id_type_gets_uuid7(self):
        assert id_type_of({}) == "uuid7" and is_uuid_id({})
        assert uuid.UUID(new_id({})).version == 7

    def test_integer_ids_are_not_uuids(self):
        assert not is_uuid_id({"id_type": "integer"})

    @pytest.mark.parametrize("dialect, column", [("mysql", "CHAR(36)"), ("postgresql", "UUID"), ("postgres", "UUID"),
                                             ("sqlite", "CHAR(36)")])
    @pytest.mark.parametrize("config", [{}, {"id_type": "uuid"}, {"id_type": "uuid7"}])
    def test_the_column_is_the_one_uuid_uses(self, dialect, column, config):
        ddl = generate_create_table("t", {**config, "schema": {"ref": {"type": "uuid"}}}, dialect)
        assert f" {column} NOT NULL PRIMARY KEY" in ddl
        assert f"ref\" {column}" in ddl or f"ref` {column}" in ddl  # a uuid field joins the id

    @pytest.mark.parametrize("dialect", ["mysql", "postgresql", "sqlite"])
    def test_integer_keeps_an_auto_increment_id(self, dialect):
        ddl = generate_create_table("t", {"id_type": "integer", "schema": {}}, dialect)
        assert "CHAR(36)" not in ddl and "UUID" not in ddl

    def test_a_stored_set_records_every_id_type(self):
        assert with_id_types({"a": {}, "b": {"id_type": "integer"}, "c": {"id_type": "uuid"}}) == {
            "a": {"id_type": "uuid7"}, "b": {"id_type": "integer"}, "c": {"id_type": "uuid"}}

    def test_a_stored_model_without_id_type_has_an_integer_id(self):
        assert stored_id_types({"a": {}, "c": {"id_type": "uuid7"}}) == {
            "a": {"id_type": "integer"}, "c": {"id_type": "uuid7"}}


NOTES = {"notes": {"table": "notes", "id_type": "uuid", "schema": {"title": {"type": "string"}}}}


class TestMigration:
    def _with_id_type(self, id_type):
        models = copy.deepcopy(NOTES)
        models["notes"]["id_type"] = id_type
        return models

    def _refused(self, old, new):
        return _refused_changes(stored_id_types(old), with_id_types(new), _STRICT_FIELD_KEYS)

    @pytest.mark.parametrize("old, new", [("uuid", "uuid7"), ("uuid7", "uuid")])
    def test_moving_between_uuid_kinds_needs_no_change(self, old, new):
        old_models, new_models = self._with_id_type(old), self._with_id_type(new)
        assert self._refused(old_models, new_models) == []
        statements, _ = compute_diff(old_models, new_models, "sqlite")
        assert not [s for s in statements if "notes" in s and not s.lstrip().startswith("--")]

    def test_integer_to_uuid7_is_refused(self):
        refused = self._refused(self._with_id_type("integer"), self._with_id_type("uuid7"))
        assert refused == ["notes: 'id_type' changed from 'integer' to 'uuid7'"]

    def test_a_stored_model_without_id_type_is_not_read_as_the_default(self):
        """A table created under the integer default has an INTEGER id: Kirak must not take it for a
        UUID table and write UUIDs into it."""
        previous = copy.deepcopy(NOTES)
        del previous["notes"]["id_type"]
        refused = self._refused(previous, copy.deepcopy(previous))
        assert refused == ["notes: 'id_type' changed from 'integer' to 'uuid7'"]

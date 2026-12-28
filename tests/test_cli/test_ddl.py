# SPDX-License-Identifier: Apache-2.0
"""Column types from kirak/cli/ddl.py."""
import pytest

from kirak.cli.ddl import generate_create_table, resolve_sql_type


@pytest.mark.parametrize("dialect", ["mysql", "postgresql", "sqlite"])
def test_a_uuid_field_and_a_uuid_id_have_the_same_column_type(dialect):
    # PostgreSQL made the id CHAR(36) and a uuid field UUID, so a join between them
    # failed with "operator does not exist: uuid = character".
    column = "UUID" if dialect == "postgresql" else "CHAR(36)"
    ddl = generate_create_table("parents", {"id_type": "uuid", "schema": {}}, dialect)
    assert f"{column} NOT NULL PRIMARY KEY" in ddl
    assert resolve_sql_type({"type": "uuid"}, dialect) == column


# A {} or [] default was written as DEFAULT {} (invalid SQL), and MySQL refuses a
# literal default on a TEXT column (json, multiselect, text).
@pytest.mark.parametrize("field, dialect, expected", [
    ({"type": "json", "default": {}}, "sqlite", "DEFAULT '{}'"),
    ({"type": "json", "default": {}}, "postgresql", "DEFAULT '{}'"),
    ({"type": "json", "default": {}}, "mysql", "DEFAULT ('{}')"),
    ({"type": "json", "default": ["a", "b"]}, "sqlite", "DEFAULT '[\"a\", \"b\"]'"),
    ({"type": "multiselect", "default": []}, "postgresql", "DEFAULT '[]'"),
    ({"type": "multiselect", "default": []}, "mysql", "DEFAULT ('[]')"),
    ({"type": "json", "default": {"note": "it's"}}, "sqlite", "DEFAULT '{\"note\": \"it''s\"}'"),
    ({"type": "text", "default": "hello"}, "mysql", "DEFAULT ('hello')"),
    ({"type": "text", "default": "hello"}, "sqlite", "DEFAULT 'hello'"),
    ({"type": "string", "default": "hello"}, "mysql", "DEFAULT 'hello'"),
    ({"type": "integer", "default": 0}, "mysql", "DEFAULT 0"),
])
def test_a_default_is_valid_sql(field, dialect, expected):
    ddl = generate_create_table("items", {"schema": {"value": field}}, dialect)
    assert f"{resolve_sql_type(field, dialect)} {expected}," in ddl

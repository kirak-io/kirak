# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""json and multiselect fields are written as JSON text (TEXT on MySQL, JSONB read as text by
asyncpg) and must be read back as the value that was written, by fetch and search. A
json field holds any JSON value, a scalar too, and every write encodes it the same way."""
import pytest

from kirak.cli.ddl import generate_create_table
from kirak.core.utils.query_builder import coerce_filter_value
from kirak.core.utils.serializer import ModelSerializer
from kirak.core.utils.validators import ModelValidator

MODEL = {
    "schema": {
        "attributes": {"type": "json"},
        "tags": {"type": "multiselect"},
        "name": {"type": "string"},
    },
}


def _read(row):
    return ModelSerializer.format_multiselect_output(MODEL, [dict(row)])[0]


def test_a_json_object_is_returned_as_an_object():
    assert _read({"attributes": '{"pages": 240}'})["attributes"] == {"pages": 240}


def test_a_json_list_is_returned_as_a_list():
    assert _read({"attributes": "[1, 2]"})["attributes"] == [1, 2]


def test_a_multiselect_is_returned_as_a_list():
    assert _read({"tags": '["new", "sale"]'})["tags"] == ["new", "sale"]


@pytest.mark.parametrize("text, value", [("5", 5), ('"hi"', "hi"), ("true", True), ('""', ""), ("null", None)])
def test_a_json_scalar_is_returned_as_its_value(text, value):
    assert _read({"attributes": text})["attributes"] == value


def test_a_value_the_driver_already_decoded_is_kept():
    assert _read({"attributes": {"pages": 1}, "tags": ["x"]}) == {"attributes": {"pages": 1}, "tags": ["x"]}


def test_text_that_is_not_json_or_not_a_multiselect_list_is_kept():
    row = _read({"attributes": "plain text", "tags": "123", "name": '{"looks": "like json"}'})
    assert row == {"attributes": "plain text", "tags": "123", "name": '{"looks": "like json"}'}


def test_null_is_kept():
    assert _read({"attributes": None, "tags": None}) == {"attributes": None, "tags": None}


@pytest.mark.parametrize("value", [5, 1.5, "hi", True, False, "", [1], {}, {"a": [1, None]}])
def test_every_json_value_is_written_as_json_text_and_read_back(value):
    data = ModelSerializer.encode_json_columns(MODEL, {"attributes": value})
    assert isinstance(data["attributes"], str)
    assert _read(data)["attributes"] == value


def test_a_json_string_is_kept_a_string_not_parsed():
    data = ModelSerializer.encode_json_columns(MODEL, {"attributes": '{"a": 1}'})
    assert _read(data)["attributes"] == '{"a": 1}'


def test_other_fields_are_encoded_only_when_a_list_or_dict():
    data = ModelSerializer.encode_json_columns(MODEL, {"tags": ["x"], "name": "5", "attributes": None})
    assert data == {"tags": '["x"]', "name": "5", "attributes": None}


@pytest.mark.parametrize("value", [object(), float("nan"), {"when": object()}])
def test_a_value_json_cannot_hold_is_refused_by_validation(value):
    with pytest.raises(ValueError, match="attributes"):
        ModelValidator.validate_field_value(MODEL, "attributes", value)


def test_a_json_filter_compares_with_the_stored_text():
    assert coerce_filter_value(MODEL, "attributes", "=", "hi") == '"hi"'
    assert coerce_filter_value(MODEL, "attributes", "=", 5) == "5"
    assert coerce_filter_value(MODEL, "attributes", "IN", [1, "a"]) == ["1", '"a"']
    assert coerce_filter_value(MODEL, "attributes", "IS NULL", True) is True


@pytest.mark.parametrize("dialect, clause", [
    ("postgresql", "DEFAULT '0'"), ("sqlite", "DEFAULT '0'"), ("mysql", "DEFAULT ('0')"),
])
def test_a_scalar_json_default_is_json_text(dialect, clause):
    ddl = generate_create_table("t", {"table": "t", "schema": {"n": {"type": "json", "default": 0}}}, dialect)
    assert clause in ddl
    ddl = generate_create_table("t", {"table": "t", "schema": {"n": {"type": "json", "default": "none"}}}, dialect)
    assert "'\"none\"'" in ddl

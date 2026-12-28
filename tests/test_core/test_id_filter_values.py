# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A filter on the implicit `id` is converted to the id's type. It stayed a string
(`?id=1` is text), which PostgreSQL refused for an integer column with a 500."""
import pytest

from kirak.core.exceptions import ValidationError
from kirak.core.utils.query_builder import coerce_filter_value

INTEGER_IDS = {"table": "posts", "id_type": "integer", "schema": {"title": {"type": "string"}}}
UUID_IDS = {"table": "docs", "id_type": "uuid", "schema": {"title": {"type": "string"}}}
UUID = "0b6f1c2e-0001-4c11-9a01-aa0000000001"


def test_an_integer_id_from_the_query_string_is_an_int():
    assert coerce_filter_value(INTEGER_IDS, "id", "=", "2") == 2


def test_a_list_of_ids_is_converted():
    assert coerce_filter_value(INTEGER_IDS, "id", "IN", "1,3") == [1, 3]


def test_an_id_that_is_not_a_number_is_a_400():
    with pytest.raises(ValidationError):
        coerce_filter_value(INTEGER_IDS, "id", "=", "abc")


def test_a_uuid_id_is_compared_in_its_canonical_form():
    # Not turned into a number; lower-cased so CHAR(36) columns match it too.
    assert coerce_filter_value(UUID_IDS, "id", "=", UUID.upper()) == UUID


def test_a_declared_id_field_keeps_its_declared_type():
    config = {"table": "codes", "schema": {"id": {"type": "string"}}}
    assert coerce_filter_value(config, "id", "=", "007") == "007"

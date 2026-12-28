# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A selection, sort or GraphQL field the model does not declare is a 400, not a silent
drop. An integer outside the 64-bit range is a 400 before the query, not a 500."""
import pytest

from kirak.core.exceptions import ValidationError
from kirak.core.operations.fetch import _fetch
from kirak.core.operations.graphql import KirakGraphQLTranslator
from kirak.core.utils.query_builder import build_order_by_clause, coerce_filter_value
from tests.test_core._contract_helpers import fake_kirak

_ACCESS = {"fetch": [{"role": "*"}], "search": [{"role": "*"}]}
_MODELS = {
    "users": {"table": "users", "id_type": "integer", "schema": {"email": {"type": "string"}}, "access": _ACCESS},
    "notes": {
        "table": "notes", "id_type": "integer",
        "schema": {
            "name": {"type": "string"},
            "count": {"type": "integer"},
            "owner_id": {"type": "integer", "foreign_key": True, "relationship": {"model": "users"}},
        },
        "access": _ACCESS,
    },
}
_ADMIN = {"id": 1, "role": "admin", "token": None}


@pytest.mark.parametrize("query", [
    "{ notes { id nope } }",
    "{ notes { name nope } }",
    "{ notes(order_by: {field: \"nope\"}) { id } }",
    "{ notes { owner_id { email nope } } }",
])
def test_graphql_unknown_field_is_refused(query):
    with pytest.raises(ValidationError, match="nope"):
        KirakGraphQLTranslator(_MODELS).translate_to_operations(query, _ADMIN)


def test_graphql_declared_and_implicit_fields_are_allowed():
    KirakGraphQLTranslator(_MODELS).translate_to_operations(
        "{ notes { id created_at name owner_id { email } } }", _ADMIN)


@pytest.mark.asyncio
async def test_rest_unknown_order_by_field_is_refused():
    with pytest.raises(ValidationError, match="nope"):
        await _fetch(fake_kirak(_MODELS), "notes", {"order_by": "nope"}, _ADMIN)


def test_unknown_order_by_field_builds_no_clause():
    with pytest.raises(ValidationError, match="nope"):
        build_order_by_clause("name,nope", "ASC", ["id", "name"], _MODELS["notes"])


@pytest.mark.parametrize("value", [2 ** 63, 2 ** 70, -(2 ** 63) - 1, "1" + "0" * 30])
def test_integer_outside_64_bits_is_refused(value):
    with pytest.raises(ValidationError, match="Invalid filter value for id"):
        coerce_filter_value(_MODELS["notes"], "id", "=", value)


@pytest.mark.parametrize("value", [2 ** 63 - 1, -(2 ** 63), "42"])
def test_integer_inside_64_bits_is_accepted(value):
    coerce_filter_value(_MODELS["notes"], "id", "=", value)


@pytest.mark.asyncio
async def test_rest_out_of_range_id_is_a_validation_error():
    with pytest.raises(ValidationError):
        await _fetch(fake_kirak(_MODELS), "notes", {"where": {"id": 2 ** 70}}, _ADMIN)

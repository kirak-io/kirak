# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Sorting by a field with "sortable": false is a 400, for every role, in REST and
GraphQL. REST dropped the field from ORDER BY and answered 200; GraphQL with a relationship
sorted by it."""
import pytest

from kirak.core.exceptions import DatabaseError, ValidationError
from kirak.core.operations.fetch import _fetch
from kirak.core.operations.graphql import KirakGraphQLTranslator
from kirak.core.operations.search import _search
from tests.test_core._contract_helpers import fake_kirak

_ACCESS = {"fetch": [{"role": "*"}], "search": [{"role": "*"}]}
_MODELS = {
    "users": {"table": "users", "schema": {"email": {"type": "string"}}, "access": _ACCESS},
    "notes": {
        "table": "notes",
        "schema": {
            "name": {"type": "string", "searchable": True},
            "secret_note": {"type": "string", "sortable": False},
            "owner_id": {"type": "integer", "foreign_key": True, "relationship": {"model": "users"}},
        },
        "access": _ACCESS,
    },
}
_ADMIN = {"id": 1, "role": "admin", "token": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,params", [
    (_fetch, {"order_by": "secret_note"}),
    (_fetch, {"order_by": "-secret_note"}),
    (_fetch, {"order_by": "name,secret_note DESC"}),
    (_search, {"search": "a", "order_by": "secret_note"}),
])
async def test_rest_sort_by_an_unsortable_field_is_refused(operation, params):
    with pytest.raises(ValidationError, match="secret_note"):
        await operation(fake_kirak(_MODELS), "notes", params, _ADMIN)


@pytest.mark.parametrize("query", [
    '{ notes(order_by: {field: "secret_note", dir: "DESC"}) { id } }',
    # With a relationship the query takes the join path, which sorted by the field.
    '{ notes(order_by: {field: "secret_note"}) { id owner_id { email } } }',
    '{ notes_aggregate(group_by: "secret_note", order_by: {field: "secret_note"}) { count } }',
])
def test_graphql_sort_by_an_unsortable_field_is_refused(query):
    with pytest.raises(ValidationError, match="secret_note"):
        KirakGraphQLTranslator(_MODELS).translate_to_operations(query, _ADMIN)


def test_graphql_sort_by_a_sortable_field_is_allowed():
    ops = KirakGraphQLTranslator(_MODELS).translate_to_operations(
        '{ notes(order_by: {field: "name"}) { id owner_id { email } } }', _ADMIN)
    assert ops["operations"][0]["params"]["order_by"] == {"field": "name"}


@pytest.mark.asyncio
@pytest.mark.parametrize("params", [{"order_by": "name"}, {}])
async def test_sortable_fields_and_the_model_default_order_are_allowed(params):
    # A model's own default_order is configuration, not a request, so it is not refused.
    models = {**_MODELS, "notes": {**_MODELS["notes"], "default_order": "secret_note"}}
    try:
        await _fetch(fake_kirak(models), "notes", params, _ADMIN)
    except DatabaseError:
        pass  # the fake database cannot answer; the check runs before it

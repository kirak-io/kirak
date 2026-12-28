# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A GraphQL query's where must refuse what it cannot apply. A filter with an operator Kirak
does not know (status: {bogus: "x"}) used to be dropped, which silently returned rows the
caller had filtered out."""
import pytest

from kirak.core.exceptions import ValidationError
from kirak.core.operations.graphql import _graphql_where_to_rest_query

_MODEL = {"schema": {"status": {"type": "string"}, "priority": {"type": "integer"}}}


def test_unknown_operator_is_refused_not_dropped():
    with pytest.raises(ValidationError, match="bogus"):
        _graphql_where_to_rest_query({"status": {"bogus": "x"}}, _MODEL)


def test_unknown_operator_beside_a_known_one_is_refused():
    with pytest.raises(ValidationError, match="bogus"):
        _graphql_where_to_rest_query({"priority": {"gte": 3, "bogus": 1}}, _MODEL)


def test_unknown_field_is_refused_not_dropped():
    with pytest.raises(ValidationError, match="nope"):
        _graphql_where_to_rest_query({"nope": "x"}, _MODEL)


def test_known_filters_are_unchanged():
    query = _graphql_where_to_rest_query({"status": {"eq": "open"}, "priority": {"gte": 3}}, _MODEL)
    assert query == {"status": "open", "priority__gte": 3}

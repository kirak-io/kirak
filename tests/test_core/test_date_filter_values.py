# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Date and datetime values sent as ISO-8601 strings: filters and writes parse them
to the date / naive UTC datetime the column holds, so PostgreSQL gets a value asyncpg
accepts and MySQL gets the same one. A string that is not a date is a 400."""
from datetime import date, datetime

import pytest

from kirak.core.exceptions import ValidationError
from kirak.core.operations.graphql import _build_where_clauses
from kirak.core.utils.query_builder import coerce_filter_value
from kirak.core.utils.validators import ModelValidator

MODEL = {"schema": {
    "name": {"type": "string"},
    "starts_at": {"type": "datetime"},
    "stamped": {"type": "timestamp"},
    "due_on": {"type": "date"},
}}
SEPT_1 = datetime(2026, 9, 1)


class TestFilterValues:
    @pytest.mark.parametrize("field", ["created_at", "updated_at", "deleted_at", "starts_at", "stamped"])
    def test_a_date_string_on_a_datetime_column_is_a_datetime(self, field):
        assert coerce_filter_value(MODEL, field, ">=", "2026-09-01") == SEPT_1

    @pytest.mark.parametrize("value", ["2026-09-01T12:00:00Z", "2026-09-01T17:30:00+05:30", "2026-09-01 12:00:00"])
    def test_a_datetime_string_is_naive_utc(self, value):
        assert coerce_filter_value(MODEL, "created_at", "<", value) == datetime(2026, 9, 1, 12, 0)

    def test_a_date_column_gets_a_date(self):
        assert coerce_filter_value(MODEL, "due_on", "=", "2026-09-01") == date(2026, 9, 1)

    def test_in_takes_a_comma_separated_string_or_a_list(self):
        expected = [SEPT_1, datetime(2026, 9, 2)]
        assert coerce_filter_value(MODEL, "created_at", "IN", "2026-09-01, 2026-09-02") == expected
        assert coerce_filter_value(MODEL, "created_at", "NOT IN", ["2026-09-01", "2026-09-02"]) == expected

    def test_between_parses_both_ends(self):
        assert coerce_filter_value(MODEL, "due_on", "BETWEEN", ["2026-09-01", "2026-09-30"]) == [
            date(2026, 9, 1), date(2026, 9, 30),
        ]

    @pytest.mark.parametrize("value", [SEPT_1, date(2026, 9, 1)])
    def test_a_non_string_is_left_alone(self, value):
        assert coerce_filter_value(MODEL, "created_at", "=", value) is value

    @pytest.mark.parametrize("field, operator", [("name", "="), ("created_at", "LIKE"), ("created_at", "IS NULL"),
                                                 ("unknown", "=")])
    def test_other_fields_and_operators_are_left_alone(self, field, operator):
        assert coerce_filter_value(MODEL, field, operator, "today") == "today"

    @pytest.mark.parametrize("field, value", [("created_at", "today"), ("due_on", "2026-09-01T12:00:00"),
                                              ("created_at", "2026-13-01")])
    def test_a_string_that_is_not_a_date_is_a_validation_error(self, field, value):
        with pytest.raises(ValidationError, match=field):
            coerce_filter_value(MODEL, field, ">=", value)

    def test_graphql_where_clauses_parse_dates(self):
        _, params, _ = _build_where_clauses(
            {"created_at": {"gte": "2026-09-01", "in": ["2026-09-01"]}, "due_on": "2026-09-01"}, MODEL, None, 0,
        )
        assert params == [SEPT_1, SEPT_1, date(2026, 9, 1)]

    def test_graphql_where_clauses_refuse_a_bad_date(self):
        with pytest.raises(ValidationError):
            _build_where_clauses({"created_at": {"gte": "today"}}, MODEL, None, 0)


class TestWriteValues:
    @pytest.mark.parametrize("field_type", ["timestamp", "datetime"])
    def test_a_datetime_string_is_naive_utc(self, field_type):
        value = ModelValidator.validate_field_type("f", "2026-09-01T17:30:00+05:30", field_type)
        assert value == datetime(2026, 9, 1, 12, 0)

    def test_a_date_string_is_a_date(self):
        assert ModelValidator.validate_field_type("f", "2026-09-01", "date") == date(2026, 9, 1)

    @pytest.mark.parametrize("field_type, value", [("datetime", "soon"), ("date", "2026-09-01T12:00:00")])
    def test_a_string_that_is_not_a_date_is_refused(self, field_type, value):
        with pytest.raises(ValueError, match=f"Invalid {field_type} value for field f"):
            ModelValidator.validate_field_type("f", value, field_type)

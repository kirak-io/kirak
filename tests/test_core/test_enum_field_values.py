# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""enum restricts a field to its listed values whatever the field's type. It used to be
checked on string fields only, so an integer enum accepted any number."""
import pytest
from jsonschema import Draft7Validator

from kirak.core.model_schemas import FIELD_TYPES, field_info, field_schema
from kirak.core.utils.validators import ModelValidator

RATING = {"schema": {"rating": {"type": "integer", "enum": [1, 2, 3, 4, 5]}}}


def _validate(config, value):
    return ModelValidator.validate_field_value(config, next(iter(config["schema"])), value, action="create")[1]


@pytest.mark.parametrize("value, stored", [(5, 5), ("5", 5), (4.0, 4)])
def test_an_integer_in_the_enum_is_accepted_after_conversion(value, stored):
    assert _validate(RATING, value) == stored


@pytest.mark.parametrize("value", [0, 6, "6"])
def test_an_integer_outside_the_enum_is_refused(value):
    with pytest.raises(ValueError, match="Field rating must be one of: 1, 2, 3, 4, 5"):
        _validate(RATING, value)


def test_a_float_enum():
    config = {"schema": {"ratio": {"type": "float", "enum": [0.5, 1.0]}}}
    assert _validate(config, "0.5") == 0.5
    with pytest.raises(ValueError, match="must be one of: 0.5, 1.0"):
        _validate(config, 0.25)


def test_a_string_enum_still_works():
    config = {"schema": {"status": {"type": "string", "enum": ["draft", "published"]}}}
    assert _validate(config, "draft") == "draft"
    with pytest.raises(ValueError, match="must be one of: draft, published"):
        _validate(config, "hidden")


TAGS = {"schema": {"tags": {"type": "multiselect", "enum": ["new", "sale"]}}}


def test_a_multiselect_enum_accepts_listed_items():
    assert _validate(TAGS, ["new", "sale"]) == ["new", "sale"]


def test_a_multiselect_enum_refuses_an_unlisted_item():
    with pytest.raises(ValueError, match="Field tags must be one of: new, sale"):
        _validate(TAGS, ["new", "free"])


def test_a_multiselect_without_enum_takes_any_items():
    assert _validate({"schema": {"tags": {"type": "multiselect"}}}, ["anything"]) == ["anything"]

def test_a_multiselect_enum_is_described_on_its_items():
    """A list is never one of the strings, so an enum beside "type": "array" allows no value at all."""
    field = field_info("tags", TAGS["schema"]["tags"])
    schema = field_schema(field)
    assert not list(Draft7Validator(schema).iter_errors(["new", "sale"]))
    assert list(Draft7Validator(schema).iter_errors(["free"]))
    assert "enum" not in FIELD_TYPES["multiselect"]["items"]

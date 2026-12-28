# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""An email field accepts only valid email addresses. Before, any string was stored although
models.md says the value is validated as a valid email address."""
import pytest

from kirak.core.utils.query_builder import coerce_filter_value
from kirak.core.utils.validators import ModelValidator


@pytest.mark.parametrize("value", [
    "a@example.com",
    "first.last+tag@sub.example.co.uk",
    "UPPER@Example.COM",
    "tiktok_-000p_n_wak756@social.kirak",
])
def test_a_valid_address_is_stored_as_sent(value):
    assert ModelValidator.validate_field_type("contact", value, "email") == value


@pytest.mark.parametrize("value", ["not-an-email", "a@b", "a b@example.com", "a@@example.com", "@example.com", 5])
def test_anything_else_is_refused(value):
    with pytest.raises(ValueError, match="Invalid email value for field contact"):
        ModelValidator.validate_field_type("contact", value, "email")


def test_null_is_left_alone():
    assert ModelValidator.validate_field_type("contact", None, "email") is None


def test_a_create_reports_the_field():
    config = {"schema": {"contact": {"type": "email", "required": True}}}
    with pytest.raises(ValueError, match="Invalid email value for field contact: not-an-email"):
        ModelValidator.validate_field_value(config, "contact", "not-an-email", action="create")


def test_an_update_is_validated_too():
    config = {"schema": {"contact": {"type": "email"}}}
    with pytest.raises(ValueError, match="Invalid email value for field contact"):
        ModelValidator.validate_field_value(config, "contact", "not-an-email", action="update")


def test_an_empty_value_is_not_validated():
    config = {"schema": {"contact": {"type": "email"}}}
    assert ModelValidator.validate_field_value(config, "contact", "", action="create") == ("contact", "")


@pytest.mark.parametrize("operator", ["LIKE", "ILIKE", "=", "IN"])
def test_a_filter_value_is_not_validated_as_an_email(operator):
    """Searches use fragments such as %@gmail.com; only writes validate."""
    config = {"schema": {"contact": {"type": "email"}}}
    expected = ["%@gmail.com"] if operator == "IN" else "%@gmail.com"  # an IN filter is a list
    assert coerce_filter_value(config, "contact", operator, "%@gmail.com") == expected

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A uuid field accepts only UUIDs, stored in canonical form. Before, any string reached the
database: PostgreSQL refused it with a 500 and MySQL's CHAR(36) stored it."""
import uuid

import pytest

from kirak.core.utils.validators import ModelValidator

CANONICAL = "0b6f1c2e-0001-4c11-9a01-aa0000000001"


@pytest.mark.parametrize("value", [
    CANONICAL,
    CANONICAL.upper(),
    "0b6f1c2e00014c119a01aa0000000001",
    "{0b6f1c2e-0001-4c11-9a01-aa0000000001}",
    uuid.UUID(CANONICAL),
])
def test_a_uuid_is_stored_in_canonical_form(value):
    assert ModelValidator.validate_field_type("reference", value, "uuid") == CANONICAL


@pytest.mark.parametrize("value", ["not-a-uuid", "0b6f1c2e-0001-4c11-9a01", 12345])
def test_anything_else_is_refused(value):
    with pytest.raises(ValueError, match="Invalid uuid value for field reference"):
        ModelValidator.validate_field_type("reference", value, "uuid")


def test_a_create_reports_the_field():
    config = {"schema": {"reference": {"type": "uuid", "required": True}}}
    with pytest.raises(ValueError, match="Invalid uuid value for field reference: not-a-uuid"):
        ModelValidator.validate_field_value(config, "reference", "not-a-uuid", action="create")

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""An upsert names its row's key in where: the primary key, one unique field, or one unique
index. The database resolves the conflict on that one constraint, so nothing else is taken."""
import pytest

from kirak.core.exceptions import ValidationError
from kirak.core.operations.upsert import _upsert, conflict_key
from tests.test_core._contract_helpers import fake_kirak

MODEL = {
    "table": "items",
    "schema": {
        "sku": {"type": "string", "unique": True},
        "email": {"type": "string", "unique": True},
        "shop": {"type": "string"},
        "code": {"type": "string"},
        "qty": {"type": "integer"},
    },
    "indexes": [{"columns": ["shop", "code"], "unique": True}, {"columns": ["qty"]}],
    "access": {"upsert": [{"role": "admin"}], "create": [{"role": "admin"}]},
}
ADMIN = {"role": "admin", "token": None}


@pytest.mark.parametrize("where", [{"id": 4}, {"sku": "A1"}, {"shop": "s", "code": "c"}])
def test_the_primary_key_a_unique_field_or_a_unique_index_is_a_key(where):
    assert conflict_key(MODEL, where, "admin") == where


@pytest.mark.parametrize("where,message", [
    ({}, "requires 'where'"),
    ({"qty": 3}, "must name the primary key"),                # an index that is not unique
    ({"sku": "A1", "email": "a@b.c"}, "must name the primary key"),  # two unique fields, no one constraint
    ({"shop": "s"}, "must name the primary key"),             # part of a unique index
    ({"sku__ne": "A1"}, "equality only"),
    ({"sku": None}, "cannot be null"),
])
def test_anything_else_is_refused(where, message):
    with pytest.raises(ValidationError, match=message):
        conflict_key(MODEL, where, "admin")


async def test_the_key_must_not_repeat_in_data():
    with pytest.raises(ValidationError, match="leave it out of 'data'"):
        await _upsert(fake_kirak({"items": MODEL}), "items", {"where": {"sku": "A1"}, "data": {"sku": "B2"}}, ADMIN)


async def test_an_upsert_without_where_is_refused_not_inserted():
    with pytest.raises(ValidationError, match="requires 'where'"):
        await _upsert(fake_kirak({"items": MODEL}), "items", {"data": {"sku": "A1", "qty": 1}}, ADMIN)

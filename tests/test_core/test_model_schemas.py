# SPDX-License-Identifier: Apache-2.0
"""kirak/core/model_schemas.py: a model's fields, records and the params of each CRUD operation."""
import pytest
from jsonschema import Draft7Validator

from kirak.catalog.specs.core import CRUD_OPERATIONS
from kirak.core.model_schemas import model_fields, operation_input_schema, record_schemas

POSTS = {
    "soft_delete": True,
    "schema": {
        "title": {"type": "string", "required": True, "searchable": True, "max_length": 200},
        "status": {"type": "string", "enum": ["draft", "published"], "default": "draft"},
        "views": {"type": "integer"},
        "password": {"type": "string"},
    },
    "access": {"fields": {"password": {"read": [], "write": ["user"]}}},
}
FIELDS = model_fields(POSTS)


def _valid(operation, params):
    schema = operation_input_schema(FIELDS, operation)
    Draft7Validator.check_schema(schema)
    return not list(Draft7Validator(schema).iter_errors(params))


def test_fields_order_and_implicit_columns():
    assert [f.name for f in FIELDS] == ["id", "title", "status", "views", "password", "created_at", "updated_at", "deleted_at"]
    assert [f.name for f in model_fields({"schema": {}, "id_type": "uuid"})][0] == "id"
    assert model_fields({"schema": {}, "id_type": "uuid"})[0].type == "uuid"


def test_record_schemas():
    record, create, update = record_schemas(FIELDS)
    assert "password" not in record["properties"] and "password" in create["properties"]
    assert "id" not in create["properties"] and "id" in record["properties"]
    assert create["required"] == ["title"]  # status has a default
    assert "required" not in update


@pytest.mark.parametrize("operation", CRUD_OPERATIONS)
def test_every_operation_has_a_valid_schema(operation):
    Draft7Validator.check_schema(operation_input_schema(FIELDS, operation))


def test_reads_take_filters_under_where_and_paging_beside_it():
    assert _valid("fetch", {"where": {"status": "published", "views__gte": 10}, "limit": 5, "order_by": "views",
                            "order": "DESC"})
    assert _valid("fetch", {"where": {"status__in": ["draft", "published"], "deleted_at__is_null": True}})
    assert not _valid("fetch", {"status": "published"})          # a filter outside where
    assert not _valid("fetch", {"where": {"status": "archived"}})  # not an allowed value
    assert not _valid("fetch", {"where": {"views__near": 3}})    # unknown operator
    assert not _valid("fetch", {"where": {"password": "x"}})     # write-only fields are not filters
    assert not _valid("fetch", {"where": {"nope": 1}})
    assert not _valid("fetch", {"limit": 0})


def test_search_needs_a_term_and_count_groups():
    assert _valid("search", {"search": "kirak", "where": {"status": "published"}})
    assert not _valid("search", {"where": {"status": "published"}})
    assert _valid("count", {"group_by": "status"}) and not _valid("count", {"group_by": "password"})
    assert _valid("exists", {"where": {"title": "x"}})
    assert not _valid("exists", {})


def test_writes():
    assert _valid("create", {"data": {"title": "Hi"}})
    assert _valid("create", {"data": [{"title": "a"}, {"title": "b"}]})
    assert not _valid("create", {"data": {"status": "draft"}})   # title is required
    assert not _valid("create", {"data": {"title": "x", "id": 5}})  # id is set by Kirak
    assert _valid("upsert", {"where": {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0003"}, "data": {"title": "x"}})
    assert not _valid("upsert", {"data": {"title": "x"}})        # where is the key, required
    assert _valid("update", {"where": {"views__lt": 3}, "data": {"status": "published"}})
    assert not _valid("update", {"data": {"status": "published"}})  # where is required
    assert not _valid("update", {"where": {"nope": 1}, "data": {}})
    assert _valid("restore", {"where": {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0003"}, "data": {}})
    assert _valid("delete", {"where": {"id__in": ["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]}}) and _valid("destroy", {"where": {"status": "draft"}})
    assert not _valid("delete", {"ids": [1, 2]})


def test_openapi_record_bodies_stay_open():
    _, create, update = record_schemas(FIELDS)
    assert "additionalProperties" not in create and "additionalProperties" not in update


def test_unknown_operation():
    with pytest.raises(ValueError, match="Unknown CRUD operation"):
        operation_input_schema(FIELDS, "explode")


OWNED = {
    "schema": {"title": {"type": "string", "required": True}, "owner_id": {"type": "uuid", "required": True},
               "team_id": {"type": "uuid", "required": True}, "kind": {"type": "string", "required": True}},
    "access": {"create": [{"role": "user", "condition": "owner_id = {user_id}"},
                          {"role": "editor", "condition": "owner_id = {user_id} AND kind = {kind}"},
                          {"role": "admin"}]},
}


def test_a_create_does_not_require_the_owner_kirak_sets():
    _, create, _ = record_schemas(model_fields(OWNED))
    assert create["required"] == ["title", "team_id", "kind"]
    assert "owner_id" in create["properties"]   # a role without the condition still sends it


def test_a_create_does_not_require_the_tenant():
    _, create, _ = record_schemas(model_fields({**OWNED, "tenant": "team_id"}))
    assert create["required"] == ["title", "kind"]


def test_a_create_where_kirak_sets_every_required_field_requires_none():
    model = {"schema": {"owner_id": {"type": "uuid", "required": True}}, "access": OWNED["access"]}
    assert "required" not in record_schemas(model_fields(model))[1]

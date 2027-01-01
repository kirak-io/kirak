# SPDX-License-Identifier: Apache-2.0
"""operation_result_schema: every CRUD operation's real answer matches the schema openapi.json publishes."""
import pytest
from jsonschema import Draft7Validator

from kirak.catalog.specs.core import CRUD_OPERATIONS
from kirak.core.context import as_system
from kirak.core.model_schemas import model_fields, operation_result_schema, record_schemas
from tests.db_engines import sqlite_engine

_ACCESS = {op: [{"role": "system"}] for op in
           ("fetch", "search", "count", "exists", "create", "update", "upsert", "delete", "destroy", "restore")}
_SCHEMA = {
    "title": {"type": "string", "required": True, "searchable": True},
    "slug": {"type": "string", "unique": True},
    "status": {"type": "string"},
}
MODELS = {
    "posts": {"table": "posts", "soft_delete": True, "schema": _SCHEMA, "access": _ACCESS},
    "logs": {"table": "logs", "id_type": "integer", "schema": _SCHEMA, "access": _ACCESS},
}


@pytest.fixture
async def engine(tmp_path):
    engine = await sqlite_engine(tmp_path / "kirak.db", MODELS)
    with as_system():
        yield engine
    await engine.db.disconnect()


def _schema(model, operation):
    fields = model_fields(MODELS[model])
    return operation_result_schema(fields, operation, record_schemas(fields)[0])


def _checked(model, operation, response):
    """The answer's data, after checking it against the schema and for keys the schema does not name."""
    data = response["data"]
    schema = _schema(model, operation)
    errors = [e.message for e in Draft7Validator(schema).iter_errors(data)]
    assert not errors, f"{operation}: {errors}"
    if isinstance(data, dict):
        shapes = schema.get("anyOf", [schema])
        assert any(set(shape.get("required", [])) <= set(data) <= set(shape.get("properties", {}))
                   or "additionalProperties" in shape for shape in shapes), f"{operation}: {sorted(data)}"
    return data


@pytest.mark.parametrize("model", sorted(MODELS))
async def test_single_record_answers(engine, model):
    created = _checked(model, "create", await engine.create(model, {"title": "a", "slug": "a", "status": "draft"}))
    where = {"id": created["id"]}
    _checked(model, "count", await engine.count(model))
    assert _checked(model, "count", await engine.count(model, group_by="status")) == {"draft": 1}
    _checked(model, "exists", await engine.exists(model, where))
    assert _checked(model, "update", await engine.update(model, where, {"status": "x"}))["id"] == created["id"]
    assert _checked(model, "update", await engine.update(model, {"slug": "none"}, {"status": "x"}))["updated_count"] == 0
    _checked(model, "upsert", await engine.upsert(model, {"slug": "a"}, {"title": "b"}))


@pytest.mark.parametrize("model", sorted(MODELS))
async def test_answers_for_several_records(engine, model):
    created = _checked(model, "create", await engine.create(model, [
        {"title": "a", "slug": "a"}, {"title": "b", "slug": "b"}, {"slug": "no title"}]))
    assert created["inserted_count"] == 2 and created["failed_count"] == 1
    ids = created["inserted_ids"]
    several = _checked(model, "update", await engine.update(model, {"id__in": ids}, {"status": "x"}))
    assert sorted(several["id"]) == sorted(ids)
    bulk = _checked(model, "update", await engine.update(
        model, None, [{"id": ids[0], "status": "y"}, {"status": "no id"}]))
    assert bulk["updated_ids"] == [ids[0]] and bulk["failed_count"] == 1


async def test_delete_restore_and_destroy_answers(engine):
    for model, operation in (("posts", "delete"), ("logs", "destroy")):
        ids = (await engine.create(model, [{"title": "a", "slug": "a"}, {"title": "b", "slug": "b"}]))["data"]["inserted_ids"]
        remove = getattr(engine, operation)
        one = _checked(model, operation, await remove(model, {"slug": "a"}))
        assert one == {"deleted_count": 1}
        assert _checked(model, operation, await remove(model, {"id__in": ids}))["total_attempted"] == 2
    _checked("posts", "restore", await engine.restore("posts", {"slug": "a"}))


@pytest.mark.parametrize("operation", sorted(CRUD_OPERATIONS))
def test_every_operation_describes_its_answer(operation):
    schema = _schema("posts", operation)
    Draft7Validator.check_schema(schema)
    assert schema


def test_the_id_follows_the_models_id_type():
    assert _schema("posts", "upsert")["properties"]["id"] == {"type": "string", "format": "uuid"}
    assert _schema("logs", "upsert")["properties"]["id"] == {"type": "integer"}


def test_unknown_operation():
    with pytest.raises(ValueError):
        _schema("posts", "nope")

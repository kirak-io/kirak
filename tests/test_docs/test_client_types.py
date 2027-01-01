# SPDX-License-Identifier: Apache-2.0
"""client_description: what it says about each model, checked against what the CRUD operations take and answer."""
import json

import pytest
from jsonschema import Draft7Validator

from kirak.core.context import as_system
from kirak.docs.client_types import _plain as _plain_schema
from tests.client_types import MODELS, describe, describe_sample
from tests.db_engines import sqlite_engine

FULL = {
    "title": "a", "path": "a", "status": "live", "order": 3, "price": 19.99, "rating": 4.5, "featured": True,
    "published_on": "2026-12-31", "published_at": "2026-12-31T10:00:00Z", "tags": ["new"], "meta": {"a": [1, None]},
    "owner_email": "ada@example.com", "ref": "0193f7a2-6c1e-7b4d-9a2f-3e8c5d1b7a90", "secret": "x", "notes": "n",
}


@pytest.fixture(scope="module")
def description():
    return describe()


@pytest.fixture
async def engine(tmp_path):
    engine = await sqlite_engine(tmp_path / "kirak.db", MODELS)
    with as_system():
        yield engine
    await engine.db.disconnect()


def _plain(description, schema):
    """The schema with its $refs written in place, a "partial" one without the required properties."""
    if isinstance(schema, list):
        return [_plain(description, item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    if "$ref" in schema:
        model, part = schema["$ref"].split("/")[2:]
        named = description["models"][model][part]
        return {**named, "required": []} if schema.get("partial") else named
    return {key: _plain(description, value) for key, value in schema.items()}


def _errors(description, schema, value):
    """Why value does not fit the schema."""
    return [e.message for e in Draft7Validator(_plain(description, schema)).iter_errors(value)]


def _calls(description, operation):
    """The calls of an operation with one method."""
    [entry] = description["operations"][operation]
    return entry["calls"]


def _input(call):
    return call["query"] if "query" in call else call["body"]


def _call_for(description, operation, params):
    """The first call of the operation the params fit, as a client picks it."""
    calls = _calls(description, operation)
    fitting = [call for call in calls if not _errors(description, _input(call), params)]
    assert fitting, [_errors(description, _input(call), params) for call in calls]
    return fitting[0]


def _check(description, operation, params, response):
    """The answer's data, which must fit the call these params pick."""
    data = json.loads(json.dumps(response["data"]))
    errors = _errors(description, _call_for(description, operation, params)["data"], data)
    assert not errors, f"{operation} {params}: {errors}"
    return data


@pytest.mark.parametrize("record", [FULL, {"title": "a", "path": "a"}], ids=["every field", "nulls"])
async def test_a_record_as_returned_fits_the_row(description, engine, record):
    _check(description, "articles.create", {"data": record}, await engine.create("posts", record))
    rows = _check(description, "articles.fetch", {}, await engine.fetch("posts"))
    row = description["models"]["posts"]["row"]
    # As system reads every field, so the one no role reads is there too
    assert set(rows[0]) - {"secret"} == set(row["properties"])
    assert _check(description, "articles.fetch", {"select": "id,price"},
                  await engine.fetch("posts", select="id,price"))[0].keys() == {"id", "price"}


async def test_answers_fit_the_call_their_params_pick(description, engine):
    one = {"title": "a", "path": "a", "order": 1}
    many = [{"title": "b", "path": "b"}, {"title": "c", "path": "c"}]
    created = _check(description, "articles.create", {"data": one}, await engine.create("posts", one))
    ids = _check(description, "articles.create", {"data": many}, await engine.create("posts", many))["inserted_ids"]
    _check(description, "articles.search", {"search": "a"}, await engine.search("posts", "a"))
    assert _check(description, "articles.count", {}, await engine.count("posts")) == {"count": 3}
    assert _check(description, "articles.count", {"group_by": "status"},
                  await engine.count("posts", group_by="status")) == {"draft": 3}
    where = {"id": created["id"]}
    _check(description, "articles.exists", where, await engine.exists("posts", where))
    _check(description, "articles.update", {"where": where, "data": {"price": None}},
           await engine.update("posts", where, {"price": None}))
    records = [{"id": id_, "title": "d"} for id_ in ids]
    assert _check(description, "articles.update", {"data": records},
                  await engine.update("posts", None, records))["updated_count"] == 2
    _check(description, "articles.upsert", {"where": {"path": "a"}, "data": {"title": "e"}},
           await engine.upsert("posts", {"path": "a"}, {"title": "e"}))
    _check(description, "articles.delete", {"id__in": ids}, await engine.delete("posts", {"id__in": ids}))
    _check(description, "articles.restore", {"where": {"id__in": ids}}, await engine.restore("posts", {"id__in": ids}))
    _check(description, "articles.destroy", where, await engine.destroy("posts", where))


def _sample(schema):
    """A value of a filter's schema."""
    if "enum" in schema:
        return schema["enum"][0]
    if schema["type"] == "array":
        return [_sample(schema["items"])] * schema.get("minItems", 1)
    if schema["type"] == "string":
        return {"uuid": FULL["ref"], "date": "2026-12-31", "date-time": "2026-12-31T10:00:00Z",
                "email": "ada@example.com"}.get(schema.get("format"), "a")
    return {"integer": 1, "number": 1.5, "boolean": True}[schema["type"]]


@pytest.mark.parametrize("model", ["posts", "logs"])
async def test_every_filter_described_is_one_a_fetch_takes(description, engine, model):
    filters = description["models"][model]["filters"]["properties"]
    assert {"id", "id__in", "created_at__gte"} <= set(filters)
    for name, schema in filters.items():
        assert (await engine.fetch(model, {name: _sample(schema)}))["statusCode"] == 200, name


def test_operations_use_the_slug_and_leave_out_what_a_model_does_not_have(description):
    operations = description["operations"]
    assert {name.split(".")[1] for name in operations if name.startswith("articles.")} == {
        "fetch", "search", "count", "exists", "create", "update", "upsert", "delete", "destroy", "restore"}
    # no soft delete and nothing searchable; the internal model is not there at all
    assert {name for name in operations if not name.startswith("articles.")} == {
        "logs.fetch", "logs.count", "logs.exists", "logs.create", "logs.update", "logs.upsert", "logs.destroy"}
    assert set(description["models"]) == {"posts", "logs"}
    assert operations["articles.fetch"][0]["method"] == "GET"
    assert operations["articles.upsert"][0]["method"] == "PUT"


def test_field_access(description):
    posts = description["models"]["posts"]
    assert "secret" not in posts["row"]["properties"] and "secret" in posts["insert"]["properties"]
    assert not [name for name in posts["filters"]["properties"] if name.startswith("secret")]
    # only admins read notes, so other callers' records lack it
    assert "notes" in posts["row"]["properties"] and "notes" not in posts["row"]["required"]
    # "*" is every role; no role writes checked
    assert "checked" in posts["row"]["required"] and "checked" not in posts["insert"]["properties"]


def test_a_field_only_some_roles_write_is_not_required():
    access = {"fields": {"grade": {"write": ["admin"]}}}
    models = {"exams": {"schema": {"grade": {"type": "integer", "required": True}}, "access": access}}
    assert describe(models)["models"]["exams"]["insert"]["required"] == []


def test_a_field_filled_from_the_caller_is_not_required():
    access = {"create": [{"role": "user", "condition": "user_id = {user_id}"}]}
    models = {"notes": {"schema": {"user_id": {"type": "uuid", "required": True}}, "access": access}}
    assert describe(models)["models"]["notes"]["insert"]["required"] == []


def test_a_field_named_like_an_option_is_a_filter_where_the_option_is_not_read(description):
    def fits(operation, params):
        return any(not _errors(description, _input(call), params) for call in _calls(description, operation))

    assert fits("articles.fetch", {"order": "DESC"}) and not fits("articles.fetch", {"order": 3})
    assert fits("articles.count", {"order": 3})
    assert fits("articles.update", {"where": {"order": 3}, "data": {}})


def test_upsert_names_one_whole_key_and_its_data_may_leave_it_out(description):
    upsert = _calls(description, "logs.upsert")[0]["body"]["properties"]
    assert [sorted(key["properties"]) for key in upsert["where"]["anyOf"]] == [["id"], ["day", "host"]]
    posts = _calls(description, "articles.upsert")[0]["body"]["properties"]
    assert posts["data"]["required"] == ["title"]


def test_no_default_is_in_the_description():
    models = {"keys": {"schema": {"token": {"type": "string", "default": "default-token"}}}}
    assert "default-token" not in json.dumps(describe(models))


def test_an_app_without_models_or_crud_routes():
    assert describe({})["models"] == {} and describe({})["operations"] == {}


# ---------------------------------------------------------------------------
# Module routes and the project's own
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def sample():
    return describe_sample()


def _entries(description, operation):
    """(method, the parts of its call) of each method of an operation."""
    return [(entry["method"], sorted(entry["calls"][0])) for entry in description["operations"][operation]]


def test_a_module_route_says_where_its_input_goes(sample):
    assert _entries(sample, "auth.me") == [("GET", ["data"])]
    assert _entries(sample, "auth.login") == [("POST", ["body", "data"])]
    assert _entries(sample, "storage.list") == [("GET", ["data", "query"])]
    assert _entries(sample, "notifications.inbox.read-all") == [("PUT", ["data", "query"])]
    assert _entries(sample, "auth.mfa.methods.{method_id}") == [("DELETE", ["body", "data"])]


def test_methods_of_one_path_are_one_operation(sample):
    assert _entries(sample, "notifications.inbox") == [("GET", ["data", "query"]), ("POST", ["body", "data"])]


def test_a_route_that_reads_the_request_itself_takes_anything(sample):
    get, post = sample["operations"]["integrations.{name}.proxy"]
    assert get["calls"][0]["query"] == {"type": "object"} and "body" not in get["calls"][0]
    assert post["calls"][0]["query"] == {"type": "object"} and post["calls"][0]["body"] == {}


def test_pages_uploads_and_hidden_routes_are_left_out(sample):
    routes = {name for name in sample["operations"] if name.split(".")[0] not in ("articles", "logs")}
    assert routes == {
        "auth.login", "auth.me", "auth.mfa.methods.{method_id}", "storage.list", "notifications.inbox",
        "notifications.inbox.read-all", "notifications.inbox.{notification_id}", "integrations.{name}.proxy",
        "reports.daily", "reports.{report_id}"}


def test_a_custom_route_is_untyped(sample):
    assert _entries(sample, "reports.daily") == [("GET", ["data", "query"]), ("POST", ["body", "data", "query"])]
    assert all(entry["calls"][0]["data"] == {} for entry in sample["operations"]["reports.daily"])


def test_the_order_custom_routes_are_found_in_does_not_matter():
    routes = [{"method": m, "path": p, "body": "", "hidden": False} for m, p in (("GET", "/b"), ("POST", "/a"), ("GET", "/a"))]
    assert json.dumps(describe({}, custom=routes)) == json.dumps(describe({}, custom=routes[::-1]))


def test_a_route_never_replaces_a_models_operation():
    route = {"method": "GET", "path": "/posts/count", "body": "", "hidden": False}
    models = {"posts": {"schema": {"title": {"type": "string"}}}}
    assert describe(models, custom=[route]) == describe(models)


@pytest.mark.parametrize("schema, plain", [
    ({"type": ["string", "null"], "examples": ["a"]}, {"anyOf": [{"type": "string"}, {"type": "null"}]}),
    ({"type": "string", "enum": ["a"], "default": "a"}, {"enum": ["a"]}),
    ({"oneOf": [{"type": "string"}, {"type": "integer"}]}, {"anyOf": [{"type": "string"}, {"type": "integer"}]}),
    ({"type": "object", "additionalProperties": True}, {"type": "object", "additionalProperties": {}}),
    ({"type": "array"}, {"type": "array", "items": {}}),
    ({"description": "Anything."}, {}),
])
def test_plain_schemas(schema, plain):
    assert _plain_schema(schema) == plain


def test_error_codes_are_those_of_the_modules_described(sample):
    assert "INVALID_CREDENTIALS" in sample["error_codes"] and "STORAGE_ERROR" in sample["error_codes"]
    assert "INVALID_CREDENTIALS" not in describe()["error_codes"]

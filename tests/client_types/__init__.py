# SPDX-License-Identifier: Apache-2.0
"""The sample models and routes of the client types tests, and what is generated from them.

expected.ts is the TypeScript of them. When a change to it is intended, write it again:

    python -m tests.client_types
"""
from pathlib import Path

from kirak.docs.client_types import client_description
from kirak.docs.surface import ApiSurface, Endpoint, _model, public_models

FOLDER = Path(__file__).parent
EXPECTED = FOLDER / "expected.ts"

_SYSTEM = [{"role": "system"}]
_ACCESS = {op: _SYSTEM for op in ("fetch", "search", "count", "exists", "create", "update", "upsert",
                                  "delete", "destroy", "restore")}

MODELS = {
    # Every field type, a slug, soft delete, field access, and a field named like a query option (order)
    "posts": {
        "table": "posts", "slug": "articles", "soft_delete": True,
        "schema": {
            "title": {"type": "string", "required": True, "searchable": True},
            "path": {"type": "string", "required": True, "unique": True},
            "status": {"type": "string", "enum": ["draft", "live"], "required": True, "default": "draft"},
            "order": {"type": "integer"},
            "price": {"type": "decimal", "precision": 10, "scale": 2},
            "rating": {"type": "float"},
            "featured": {"type": "boolean"},
            "published_on": {"type": "date"},
            "published_at": {"type": "datetime"},
            "tags": {"type": "multiselect", "enum": ["new", "sale"]},
            "meta": {"type": "json"},
            "owner_email": {"type": "email"},
            "ref": {"type": "uuid"},
            "secret": {"type": "string"},
            "notes": {"type": "text"},
            "checked": {"type": "boolean", "required": True, "default": False},
        },
        "access": {**_ACCESS, "fields": {
            "secret": {"read": []},
            "notes": {"read": ["admin"], "write": ["admin"]},
            "checked": {"read": ["*"], "write": []},
        }},
    },
    # An integer id, no soft delete, nothing searchable, a unique index
    "logs": {
        "table": "logs", "id_type": "integer",
        "schema": {"line": {"type": "text", "required": True}, "day": {"type": "date"}, "host": {"type": "string"}},
        "indexes": [{"columns": ["host", "day"], "unique": True}],
        "access": _ACCESS,
    },
    "hidden": {"table": "hidden", "internal": True, "schema": {"a": {"type": "string"}}, "access": _ACCESS},
}

_ROUTES = [("fetch", "GET"), ("fetch", "POST"), ("search", "GET"), ("search", "POST"), ("count", "GET"),
           ("count", "POST"), ("exists", "GET"), ("exists", "POST"), ("create", "POST"), ("update", "PUT"),
           ("upsert", "PUT"), ("delete", "DELETE"), ("destroy", "DELETE"), ("restore", "PATCH")]


def _route(method, path, query=(), body=None, answer=None, body_kind="json", operation=""):
    """A module route with what openapi.json says of it (kirak.docs.offline)."""
    endpoint = Endpoint(method=method, path=path, operation=operation, body=body_kind if body else "")
    envelope = {"type": "object", "properties": {"status": {"type": "string"}, "data": answer}}
    return endpoint, {"parameters": list(query), "request_schema": body,
                      "response_schema": envelope if answer is not None else {}}


def _query(name, schema, required=False):
    return {"name": name, "in": "query", "required": required, "schema": schema}


_ID = {"type": ["integer", "string"], "examples": [42]}
_COUNT = {"type": "object", "properties": {"count": {"type": "integer"}}, "required": ["count"]}
_USER = {"type": "object", "properties": {"user_id": _ID, "email": {"type": ["string", "null"]}}, "required": ["user_id"]}

MODULES = {
    "auth": [
        _route("POST", "/auth/login", answer=_USER, body={
            "type": "object", "required": ["email"],
            "properties": {"email": {"type": "string"}, "flow": {"type": "string", "enum": ["web", "app"], "default": "web"},
                           "meta": {"type": "object", "additionalProperties": True}}}),
        _route("GET", "/auth/me", answer=_USER),
        _route("DELETE", "/auth/mfa/methods/{method_id}", body={"type": "object", "properties": {"code": {"type": "string"}}},
               answer={"type": "object"}),
        _route("GET", "/auth/forgot-password"),  # an HTML page
    ],
    "storage": [
        _route("POST", "/storage/upload/file", body={"type": "object"}, body_kind="form", answer=_COUNT),
        _route("GET", "/storage/list", answer={"type": "array", "items": {"type": "string"}},
               query=[_query("prefix", {"type": "string", "default": ""}),
                      _query("limit", {"anyOf": [{"type": "integer", "minimum": 1}, {"type": "null"}]})]),
    ],
    # Two methods of one path, a PUT that reads its query string, and a path beside one with a parameter
    "notifications": [
        _route("GET", "/notifications/inbox", query=[_query("user_id", {"type": "string"}, True)], answer=_COUNT),
        _route("POST", "/notifications/inbox", body=_COUNT, answer=_COUNT),
        _route("PUT", "/notifications/inbox/read-all", query=[_query("user_id", {"type": "string"}, True)], answer=_COUNT),
        _route("DELETE", "/notifications/inbox/{notification_id}", answer=_COUNT),
    ],
    # Its path, query and body are read from the request, so openapi.json shows none of them
    "integrations": [
        _route("GET", "/integrations/{name}/proxy", operation="integrations.get", answer={"type": "object"}),
        _route("POST", "/integrations/{name}/proxy", operation="integrations.post", answer={"type": "object"}),
    ],
}


def _custom(method, path, body="", hidden=False):
    return {"method": method, "path": path, "body": body, "hidden": hidden}


CUSTOM = [
    _custom("POST", "/reports/daily", "json"),
    _custom("GET", "/reports/daily"),
    _custom("GET", "/reports/{report_id:path}"),
    _custom("POST", "/reports/import", "form"),
    _custom("GET", "/reports/internal", hidden=True),
    _custom("GET", "/"),
    _custom("GET", "/files/report.pdf"),
]


def describe(models=None, modules=None, custom=()):
    models = MODELS if models is None else models
    surface = ApiSurface(
        title="", crud_prefix="/api", crud_operations=[(op, method, f"/api/{{model}}/{op}") for op, method in _ROUTES],
        graphql=None, models=[_model(name, models[name], models, None) for name in public_models(models)])
    return client_description(surface, modules, custom)


def describe_sample():
    """The description expected.ts is written from."""
    return describe(MODELS, MODULES, CUSTOM)

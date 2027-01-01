# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
What a typed client needs to know about an app's API, in no language in particular. Internal.

client_description() turns the ApiSurface, what openapi.json says of the modules' routes and the
project's own routes into plain data that a writer per language (kirak.docs.typescript) turns
into source code:

    {"format": 1,
     "models": {name: {"slug", "row", "insert", "update", "filters"}},
     "operations": {"posts.fetch": [{"method", "calls": [{"query", "body", "data"}]}]},
     "error_codes": [...]}

Every leaf is a JSON Schema. {"$ref": "#/models/posts/row"} names a model's schema; with
"partial": true every property of it may be missing. An operation has one entry per method, and
a call is one way to use it: "query" is its query string, "body" its JSON body, each only when
it takes one, and "data" the `data` of its answer. When the answer depends on what is sent, a
method has two calls, the one that needs more first, so the first call that fits is the right one.

An operation is named after its URL without the CRUD prefix: /api/posts/fetch is "posts.fetch",
/auth/mfa/methods/{method_id} is "auth.mfa.methods.{method_id}".
"""

from __future__ import annotations

import re
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from kirak.catalog.assemble import find_operation
from kirak.catalog.specs import MODULES_BY_NAME
from kirak.catalog.specs.core import CORE_ERROR_CODES
from kirak.core.model_schemas import FieldInfo, field_schema, operation_result_schema
from kirak.core.utils.query_builder import FILTER_OPERATORS
from kirak.core.utils.route_parameters import QUERY_OPTIONS
from kirak.docs.openapi import QUERY_OPERATIONS
from kirak.docs.surface import ApiSurface, Endpoint, ModelInfo

# Raised when the shape of the description, or of a file written from it, changes.
FORMAT = 1

Schema = Dict[str, Any]
# A module route, and what openapi.json says of it
DescribedRoute = Tuple[Endpoint, Dict[str, Any]]

_ANY_ROLE = "*"
_NULL = {"type": "null"}
_TEXT = {"type": "string"}
_TYPE_KEYS = ("type", "format", "enum", "items")

_NULL_CHECKS = ("__is_null", "__is_not_null")
_PATTERNS = ("__like", "__ilike")
_COMPARISONS = ("__gt", "__gte", "__lt", "__lte", "__between")
_LISTS = ("__in", "__not_in")
_TEXT_TYPES = ("string", "text", "email", "file", "image")

# Query keys an operation reads as options, so a field of that name is no filter there.
_ALL_OPTIONS: FrozenSet[str] = frozenset().union(*QUERY_OPTIONS.values())

_ANY_OBJECT: Schema = {"type": "object"}
_ANYTHING: Schema = {}
_CONVERTER = re.compile(r":[^}]+}")  # Starlette's {key:path}


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------

def _value(field: FieldInfo) -> Schema:
    return {k: v for k, v in field_schema(field).items() if k in _TYPE_KEYS}


def _object(properties: Dict[str, Schema], required: List[str]) -> Schema:
    return {"type": "object", "properties": properties, "required": required}


def _nullable(field: FieldInfo) -> bool:
    """Whether the column takes null, as the migrations create it (kirak.cli.ddl)."""
    if field.implicit:
        return field.name == "deleted_at"
    return not field.required and not field.primary_key


def _stored(field: FieldInfo) -> Schema:
    schema = _value(field)
    if schema and _nullable(field):  # a json field's schema is {}: null is one of its values
        return {"anyOf": [schema, _NULL]}
    return schema


def _roles(model: ModelInfo, field: FieldInfo, permission: str) -> Any:
    """The roles access.fields limits the field to, [] for none, or None when every role has it."""
    roles = (model.field_access.get(field.name) or {}).get(permission)
    return None if roles is None or _ANY_ROLE in roles else roles


def _row(model: ModelInfo) -> Schema:
    """A record as returned: a field some roles cannot read is missing from their answers."""
    readable = [f for f in model.fields if not f.write_only]
    return _object({f.name: _stored(f) for f in readable},
                   [f.name for f in readable if _roles(model, f, "read") is None])


def _writable(model: ModelInfo) -> List[FieldInfo]:
    return [f for f in model.fields if not f.read_only and _roles(model, f, "write") != []]


def _must_send(model: ModelInfo, field: FieldInfo) -> bool:
    """Whether every create needs the field. Not one only some roles may write: the others leave it out."""
    return (field.required and not field.has_default and not field.filled_on_create
            and _roles(model, field, "write") is None)


def _insert(model: ModelInfo, without: Tuple[str, ...] = ()) -> Schema:
    """The data of a create. The fields in `without` may be left out: an upsert's key is in where."""
    fields = _writable(model)
    return _object({f.name: _stored(f) for f in fields},
                   [f.name for f in fields if _must_send(model, f) and f.name not in without])


def _update(model: ModelInfo) -> Schema:
    return _object({f.name: _stored(f) for f in _writable(model)}, [])


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------

def _operators(field: FieldInfo) -> Tuple[str, ...]:
    """The filter suffixes that work on the field's type, "" for equality."""
    if field.type == "multiselect":  # stored as JSON text, which a pattern can search
        return _PATTERNS + _NULL_CHECKS
    if field.type == "json":
        return ("", "__ne") + _NULL_CHECKS
    if field.type == "boolean":
        return ("", "__ne") + _LISTS + _NULL_CHECKS
    patterns = _PATTERNS if field.type in _TEXT_TYPES else ()
    return ("", "__ne") + _COMPARISONS + _LISTS + patterns + _NULL_CHECKS


def _filter_value(field: FieldInfo, operator: str) -> Schema:
    if operator in _NULL_CHECKS:  # the value is not read: false would match the same rows as true
        return {"enum": [True]}
    if operator in _PATTERNS or field.type == "json":  # a query string holds a json value as text
        return _TEXT
    value = _value(field)
    if operator == "__between":
        return {"type": "array", "items": value, "minItems": 2, "maxItems": 2}
    if operator in _LISTS:
        return {"type": "array", "items": value}
    return value


def _filters(model: ModelInfo) -> Dict[str, Schema]:
    """Every filter key of the model: <field> and <field>__<operator>."""
    filters = {}
    for field in model.fields:
        if field.write_only:
            continue
        offered = _operators(field)
        for operator in ("", *FILTER_OPERATORS):
            if operator in offered:
                filters[f"{field.name}{operator}"] = _filter_value(field, operator)
    return filters


def _ref(model: ModelInfo, part: str, partial: bool = False) -> Schema:
    ref: Schema = {"$ref": f"#/models/{model.name}/{part}"}
    if partial:
        ref["partial"] = True
    return ref


def _filtered(model: ModelInfo, taken: FrozenSet[str] = frozenset(),
              options: Optional[Dict[str, Schema]] = None, required: Tuple[str, ...] = ()) -> Schema:
    """The model's filters with an operation's options beside them. A field named like an option
    ("order") is a filter wherever `taken`, the options read there, leaves the name free."""
    free = {name: schema for name, schema in _filters(model).items() if name in _ALL_OPTIONS - taken}
    properties = {**free, **(options or {})}
    if not properties:
        return _ref(model, "filters")
    return {"allOf": [_ref(model, "filters"), _object(properties, list(required))]}


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------

def _paging(select: bool) -> Dict[str, Schema]:
    options: Dict[str, Schema] = {
        "limit": {"type": "integer"}, "offset": {"type": "integer"}, "page": {"type": "integer"},
        "order_by": _TEXT, "order": {"enum": ["ASC", "DESC"]},
    }
    if select:
        options["select"] = _TEXT
    return options


def _by_query(query: Schema, data: Schema) -> Dict[str, Schema]:
    return {"query": query, "data": data}


def _by_body(body: Schema, data: Schema) -> Dict[str, Schema]:
    return {"body": body, "data": data}


def _list_calls(model: ModelInfo, op: str) -> List[Dict[str, Schema]]:
    """fetch and search: with select, a record has only the fields it names."""
    calls = []
    for select in (True, False):
        options, required = _paging(select), ("select",) if select else ()
        if op == "search":
            options, required = {"search": _TEXT, **options}, ("search", *required)
        row = _ref(model, "row", partial=select)
        calls.append(_by_query(_filtered(model, QUERY_OPTIONS[op], options, required), {"type": "array", "items": row}))
    return calls


def _count_calls(model: ModelInfo, results: List[Schema]) -> List[Dict[str, Schema]]:
    total, grouped = results
    group_by = {"enum": [f.name for f in model.fields if not f.write_only]}
    taken = QUERY_OPTIONS["count"]
    return [_by_query(_filtered(model, taken, {"group_by": group_by}, ("group_by",)), grouped),
            _by_query(_filtered(model, taken), total)]


def _create_calls(model: ModelInfo, results: List[Schema]) -> List[Dict[str, Schema]]:
    one, many = results
    insert = _ref(model, "insert")
    return [_by_body(_object({"data": insert}, ["data"]), one),
            _by_body(_object({"data": {"type": "array", "items": insert}}, ["data"]), many)]


def _update_calls(model: ModelInfo, results: List[Schema]) -> List[Dict[str, Schema]]:
    matching, by_id = results
    update = _ref(model, "update")
    id_field = next(f for f in model.fields if f.name == "id")
    record = {"allOf": [update, _object({"id": _value(id_field)}, ["id"])]}
    return [_by_body(_object({"where": _filtered(model), "data": update}, ["where", "data"]), matching),
            _by_body(_object({"data": {"type": "array", "items": record}}, ["data"]), by_id)]


def _upsert_calls(model: ModelInfo, result: Schema) -> List[Dict[str, Schema]]:
    """where is one whole key; its fields are not repeated in data."""
    fields = {f.name: f for f in model.fields}
    keys = [key for key in dict.fromkeys(model.upsert_keys)
            if all(name in fields and not fields[name].write_only for name in key)]
    where = {"anyOf": [_object({name: _value(fields[name]) for name in key}, list(key)) for key in keys]}
    data = _insert(model, without=tuple(name for key in keys for name in key))
    if data == _insert(model):
        data = _ref(model, "insert")
    return [_by_body(_object({"where": where, "data": data}, ["where", "data"]), result)]


def _calls(model: ModelInfo, op: str) -> List[Dict[str, Schema]]:
    if op in ("fetch", "search"):
        return _list_calls(model, op)
    result = operation_result_schema(model.fields, op, _ref(model, "row"))
    if op == "count":
        return _count_calls(model, result["anyOf"])
    if op == "create":
        return _create_calls(model, result["anyOf"])
    if op == "update":
        return _update_calls(model, result["anyOf"])
    if op == "upsert":
        return _upsert_calls(model, result)
    if op == "restore":
        body = _object({"where": _filtered(model), "data": _ref(model, "update")}, ["where"])
        return [_by_body(body, result)]
    # exists, delete, destroy
    return [_by_query(_filtered(model, QUERY_OPTIONS[op]), result)]


def _model_operations(surface: ApiSurface) -> Dict[str, List[Dict[str, Any]]]:
    """Each model's CRUD operations. A read has a GET and a POST route: the GET is described."""
    operations = {}
    for model in surface.models:
        for op, method, _path in surface.crud_operations:
            if op not in model.operations or (method == "POST" and op in QUERY_OPERATIONS):
                continue
            operations[f"{model.slug}.{op}"] = [{"method": method, "calls": _calls(model, op)}]
    return operations


# ---------------------------------------------------------------------------
# Module routes and the project's own
# ---------------------------------------------------------------------------

def _plain(schema: Any) -> Schema:
    """A schema of openapi.json with only what a type needs: no defaults, examples or limits."""
    if not isinstance(schema, dict):  # additionalProperties: true
        return _ANYTHING
    if "enum" in schema:
        return {"enum": schema["enum"]}
    kind = schema.get("type")
    if isinstance(kind, list):
        return {"anyOf": [_plain({**schema, "type": one}) for one in kind]}
    for union in ("anyOf", "oneOf"):
        if union in schema:
            return {"anyOf": [_plain(part) for part in schema[union]]}
    if "allOf" in schema:
        return {"allOf": [_plain(part) for part in schema["allOf"]]}
    if kind == "array":
        return {"type": "array", "items": _plain(schema.get("items"))}
    if kind == "object" and "properties" in schema:
        return _object({name: _plain(value) for name, value in schema["properties"].items()},
                       list(schema.get("required", ())))
    if kind == "object":
        return {"type": "object", "additionalProperties": _plain(schema.get("additionalProperties"))}
    return {key: schema[key] for key in ("type", "format") if key in schema}


def _query_value(schema: Schema) -> Schema:
    """A query parameter's value: leaving it out is how a query string says null."""
    plain = _plain(schema)
    values = [part for part in plain.get("anyOf", ()) if part != _NULL]
    if not values:
        return plain
    return values[0] if len(values) == 1 else {"anyOf": values}


def _open_call(method: str, data: Schema) -> Dict[str, Schema]:
    """A call whose input is not described."""
    call = {"query": _ANY_OBJECT, "data": data}
    return call if method == "GET" else {**call, "body": _ANYTHING}


def _reads_undescribed(endpoint: Endpoint) -> bool:
    """Whether the route reads a required param openapi.json does not show, as the integrations proxy does."""
    operation = find_operation(endpoint.operation) if endpoint.operation and not endpoint.body else None
    return operation is not None and any(p.required and p.name not in endpoint.not_in_body for p in operation.params)


def _module_call(endpoint: Endpoint, facts: Dict[str, Any]) -> Optional[Dict[str, Schema]]:
    """The route's call, or None for one an app's client does not call for data: a file upload, or a
    route that declares no answer (an HTML page, a redirect, a provider's webhook)."""
    answer = (facts["response_schema"] or {}).get("properties", {}).get("data")
    if answer is None or endpoint.body == "form":
        return None
    data = _plain(answer)
    if _reads_undescribed(endpoint):
        return _open_call(endpoint.method, data)
    call = {"data": data}
    query = [p for p in facts["parameters"] if p["in"] == "query"]
    if query:
        call["query"] = _object({p["name"]: _query_value(p["schema"]) for p in query},
                                [p["name"] for p in query if p["required"]])
    if facts["request_schema"] is not None:
        call["body"] = _plain(facts["request_schema"])
    return call


def _route_name(path: str) -> Optional[str]:
    """/auth/login -> auth.login, or None for a path a dotted name cannot hold: "/", a trailing
    slash, or a dot of its own."""
    segments = _CONVERTER.sub("}", path).strip().split("/")[1:]
    return ".".join(segments) if all(s and "." not in s for s in segments) else None


def _add(operations: Dict[str, List[Dict[str, Any]]], method: str, path: str, call: Dict[str, Schema]) -> None:
    """The first route of a method and path is the one the app serves."""
    name = _route_name(path)
    if name is None:
        return
    listed = operations.setdefault(name, [])
    if method not in [entry["method"] for entry in listed]:
        listed.append({"method": method, "calls": [call]})


def _error_codes(modules: Mapping[str, Any]) -> List[str]:
    specs = [MODULES_BY_NAME[name] for name in modules if name in MODULES_BY_NAME]
    codes = [*CORE_ERROR_CODES, *(code for spec in specs for code in spec.error_codes)]
    return list(dict.fromkeys(e.code for e in codes))


def client_description(surface: ApiSurface, modules: Optional[Mapping[str, Sequence[DescribedRoute]]] = None,
                       custom: Sequence[Dict[str, Any]] = ()) -> Dict[str, Any]:
    """The public models with their CRUD operations, and the routes of `modules` (each with its facts
    from openapi.json, kirak.docs.offline) and `custom` (kirak.docs.code_routes). The same project
    always gives the same description."""
    modules = modules or {}
    models = {}
    for model in surface.models:
        filters = {k: v for k, v in _filters(model).items() if k not in _ALL_OPTIONS}
        models[model.name] = {
            "slug": model.slug, "row": _row(model), "insert": _insert(model), "update": _update(model),
            "filters": _object(filters, []),
        }
    operations = _model_operations(surface)
    for endpoint, facts in (described for routes in modules.values() for described in routes):
        call = _module_call(endpoint, facts)
        if call is not None:
            _add(operations, endpoint.method, endpoint.path, call)
    for route in sorted(custom, key=lambda r: (r["path"], r["method"])):
        if not route["hidden"] and route["body"] != "form":
            _add(operations, route["method"], route["path"], _open_call(route["method"], _ANYTHING))
    return {"format": FORMAT, "models": models, "operations": operations, "error_codes": _error_codes(modules)}

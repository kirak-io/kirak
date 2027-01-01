# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
openapi.json with one set of CRUD paths per model.

The CRUD routes are a catch-all (/{model_name}/fetch), so FastAPI's own document knows no
models. build_openapi() starts from FastAPI's document -- auth, admin, module and custom
routes stay as FastAPI renders them, removes the catch-all paths and adds concrete ones
(/posts/fetch, /orders/create, ...) with request and record schemas, auth and Kirak's own
rules in x-kirak-* extensions. Requests still go through the same catch-all handlers: only
the published description changes.

A module route that runs a catalog operation (kirak.core.route_operation) also gets that
operation's params as its request body schema, where FastAPI alone sees `payload: dict`.
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

from fastapi.openapi.utils import get_openapi

from kirak.catalog.assemble import find_operation, params_schema
from kirak.core.model_schemas import (
    OPERATION_SUMMARIES,
    filters_schema,
    operation_result_schema,
    record_schemas,
)
from kirak.core.operations.graphql import _OPERATOR_MAP
from kirak.core.route_operation import FILLED_KEY, PATH_FILLS_KEY, success_envelope
from kirak.core.utils.query_builder import FILTER_OPERATORS
from kirak.docs.surface import READ_OPERATIONS, ApiSurface, ModelInfo

# The operations whose filters a query string carries: the reads (GET) and the deletes.
QUERY_OPERATIONS = (*READ_OPERATIONS, "delete", "destroy")

_REF = "#/components/"
_SECURITY = [{"bearerAuth": []}]

def _pascal(name: str) -> str:
    return "".join(part[:1].upper() + part[1:] for part in name.split("_"))


def _record_schemas(model: ModelInfo) -> Dict[str, Dict[str, Any]]:
    """<Model> (a record as returned), <Model>Create and <Model>Update (request bodies)."""
    name = _pascal(model.name)
    record, create, update = record_schemas(model.fields)
    if model.field_access:
        record["x-kirak-field-access"] = model.field_access
    return {name: record, f"{name}Create": create, f"{name}Update": update}


def _components_base() -> Dict[str, Any]:
    return {
        "securitySchemes": {
            "bearerAuth": {"type": "http", "scheme": "bearer",
                           "description": "An access token (JWT) or an API key (kirak_...)."},
        },
        "schemas": {
            "KirakSuccess": success_envelope({}),
            "KirakError": {
                "type": "object",
                "required": ["statusCode", "status", "error", "message", "data"],
                "properties": {
                    "statusCode": {"type": "integer"},
                    "status": {"type": "string", "enum": ["error"]},
                    "error": {"type": "string", "description": "Stable machine-readable code."},
                    "message": {"type": "string"},
                    "data": {"type": "null"},
                },
            },
        },
        "responses": {
            str(code): {
                "description": text,
                "content": {"application/json": {"schema": {"$ref": _REF + "schemas/KirakError"}}},
            }
            for code, text in ((400, "Invalid request"), (401, "Missing or invalid credential"),
                               (403, "Not allowed for this role"), (404, "Not found"),
                               (429, "Rate limit exceeded"))
        },
        "parameters": {
            "limit": {"name": "limit", "in": "query", "schema": {"type": "integer", "default": 10},
                      "description": "Records per page."},
            "offset": {"name": "offset", "in": "query", "schema": {"type": "integer"}},
            "page": {"name": "page", "in": "query", "schema": {"type": "integer", "minimum": 1},
                     "description": "1-based page; wins over offset."},
            "order": {"name": "order", "in": "query", "schema": {"type": "string", "enum": ["ASC", "DESC"]}},
            "select": {"name": "select", "in": "query", "schema": {"type": "string"},
                       "description": "Comma-separated fields to return."},
        },
    }


def _success(data_schema: Dict[str, Any]) -> Dict[str, Any]:
    return {"allOf": [{"$ref": _REF + "schemas/KirakSuccess"},
                      {"type": "object", "properties": {"data": data_schema}}]}


def _security(rules: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """A rule for guest, or the * wildcard (any role, guest included): a credential is optional.
    Otherwise a bearer token or API key."""
    if any(r.get("role") in ("guest", "*") for r in rules):
        return [{}] + _SECURITY
    return list(_SECURITY)


def _filter_parameters(model: ModelInfo, paging: bool = True) -> List[Dict[str, Any]]:
    params = []
    if paging:
        params = [{"$ref": _REF + f"parameters/{p}"} for p in ("limit", "offset", "page", "order", "select")]
        params.append({"name": "order_by", "in": "query",
                       "schema": {"type": "string", "enum": [f.name for f in model.fields]}})
    for name, schema in filters_schema(model.fields)["properties"].items():
        params.append({
            "name": name, "in": "query", "required": False,
            "schema": {k: v for k, v in schema.items() if k != "description"},
            "description": f"Equals; or {name}__<op> with the operators in x-kirak-filter-operators.",
        })
    return params


def _operation(model: ModelInfo, op: str, method: str, record: str) -> Dict[str, Any]:
    rules = model.access.get(op, [])
    limit = model.rate_limits.get(op)
    responses: Dict[str, Any] = {str(c): {"$ref": _REF + f"responses/{c}"} for c in (400, 401, 403, 404, 429)}
    data = operation_result_schema(model.fields, op, {"$ref": _REF + f"schemas/{record}"})
    ok: Dict[str, Any] = {"description": "Success",
                          "content": {"application/json": {"schema": _success(data)}}}
    if limit:
        ok["headers"] = {h: {"schema": {"type": "integer"}}
                         for h in ("X-RateLimit-Limit", "X-RateLimit-Remaining", "X-RateLimit-Reset")}
    responses["200"] = ok
    operation: Dict[str, Any] = {
        "tags": [model.name],
        "operationId": f"{op}_{model.name}_body" if method == "POST" and op in READ_OPERATIONS
        else f"{op}_{model.name}",
        "summary": OPERATION_SUMMARIES[op].format(m=model.name),
        "security": _security(rules),
        "responses": responses,
        "x-kirak-access": rules,
    }
    if limit:
        operation["x-kirak-rate-limit"] = {k: limit[k] for k in ("max_requests", "window_seconds", "per")}
    if op == "search":
        operation["x-kirak-searchable"] = model.searchable
    if op in QUERY_OPERATIONS and method in ("GET", "DELETE"):
        operation["parameters"] = _filter_parameters(model, paging=op in ("fetch", "search"))
        operation["x-kirak-filter-operators"] = [o.lstrip("_") for o in FILTER_OPERATORS]
        if op == "search":
            operation["parameters"].insert(0, {"name": "search", "in": "query", "required": True,
                                               "schema": {"type": "string"}})
        if op == "count":
            operation["parameters"].insert(0, {
                "name": "group_by", "in": "query",
                "schema": {"type": "string", "enum": [f.name for f in model.fields if not f.write_only]},
                "description": "Count per value of this field.",
            })
    else:
        operation["requestBody"] = {"required": True, "content": {"application/json": {"schema": _body(op, record)}}}
    return operation


def _body(op: str, record: str) -> Dict[str, Any]:
    create = {"$ref": _REF + f"schemas/{record}Create"}
    update = {"$ref": _REF + f"schemas/{record}Update"}
    where = {"type": "object", "description": "Filter; same keys as the fetch query parameters."}
    if op in READ_OPERATIONS:
        body = {"type": "object", "properties": {"where": where},
                "description": "The same options as the query string, the filters under where."}
        if op == "search":
            body["required"] = ["search"]
        return body
    if op == "create":
        return {"type": "object", "required": ["data"],
                "properties": {"data": {"oneOf": [create, {"type": "array", "items": create}]}}}
    if op == "upsert":
        key = {"type": "object", "description": "The row's key: the primary key, one unique field, or one unique index."}
        return {"type": "object", "required": ["where", "data"], "properties": {"where": key, "data": create}}
    if op == "update":
        # A bulk update names each record by its id and is refused with a where
        with_id = {"allOf": [update, {"type": "object", "required": ["id"]}]}
        return {
            "type": "object",
            "properties": {"where": where, "data": {"oneOf": [update, {"type": "array", "items": with_id}]}},
            "anyOf": [{"required": ["where", "data"]},
                      {"required": ["data"], "properties": {"data": {"type": "array"}}}],
        }
    # restore
    return {"type": "object", "required": ["where"], "properties": {"where": where, "data": update}}


def _graphql_extension(surface: ApiSurface) -> Dict[str, Any]:
    return {
        m.name: {"query": [m.slug, f"{m.slug}_aggregate"], "mutations": sorted(m.mutation_roots.values())}
        for m in surface.models
    }


def _describe_module_operations(paths: Dict[str, Any], surface: ApiSurface, schemas: Dict[str, Any]) -> None:
    """A module route that runs a catalog operation (route_operation) gets that operation's
    description, effect and, for a JSON body, its params as the request body schema --
    FastAPI alone sees only `payload: dict`. With a declared result, its 200 answer is the
    success envelope with that result as `data`."""
    for endpoints in surface.modules.values():
        for endpoint in endpoints:
            operation = find_operation(endpoint.operation) if endpoint.operation else None
            if operation is None:
                continue
            for method in endpoint.method.lower().split(","):
                described = paths.get(endpoint.path, {}).get(method)
                if described is None:
                    continue
                described.pop(FILLED_KEY, None)
                described.pop(PATH_FILLS_KEY, None)
                described.setdefault("description", operation.description)
                described["x-kirak-effect"] = operation.effect
                if endpoint.body == "json":
                    body = params_schema(operation, endpoint.not_in_body)
                    described["requestBody"] = {"required": True, "content": {"application/json": {"schema": body}}}
                ok = described.get("responses", {}).get("200")
                if operation.result is not None and ok is not None:
                    ok["content"] = {"application/json": {"schema": success_envelope(operation.result)}}
                _list_instances(described, endpoint, operation, surface.instances, schemas)


def _list_instances(described: Dict[str, Any], endpoint: Any, operation: Any,
                    instances: Dict[str, Tuple[str, ...]], schemas: Dict[str, Any]) -> None:
    """A param that takes a provider instance name (ParamSpec.instances), in the path, the query or
    the body (JSON or form), gets the app's configured names as its enum."""
    names = {p.name: instances[p.instances] for p in operation.params if instances.get(p.instances)}
    if not names:
        return
    for parameter in described.get("parameters", []):
        if parameter.get("in") not in ("path", "query"):
            continue
        listed = names.get(endpoint.param_of(parameter.get("name", "")))
        if listed:
            parameter.setdefault("schema", {})["enum"] = list(listed)
    for media in described.get("requestBody", {}).get("content", {}).values():
        body = media.get("schema", {})
        ref = body.get("$ref", "")
        if ref.startswith(_REF + "schemas/"):
            # FastAPI describes a form body as a component of its own route
            body = schemas.get(ref[len(_REF + "schemas/"):], {})
        for name, schema in body.get("properties", {}).items():
            if name in names:
                schema["enum"] = list(names[name])


def build_openapi(app: Any, surface: ApiSurface) -> Dict[str, Any]:
    schema = get_openapi(
        title=app.title, version=app.version, openapi_version=app.openapi_version,
        description=app.description, routes=app.routes, tags=app.openapi_tags, servers=app.servers,
    )
    _describe_module_operations(schema.get("paths", {}), surface, schema.get("components", {}).get("schemas", {}))
    if surface.crud_prefix is None:
        return schema

    paths: Dict[str, Any] = schema.setdefault("paths", {})
    for _op, _method, template in surface.crud_operations:
        paths.pop(template.replace("{model}", "{model_name}"), None)

    components = schema.setdefault("components", {})
    base = _components_base()
    for key, values in base.items():
        components.setdefault(key, {}).update(values)

    tags = schema.setdefault("tags", [])
    for model in surface.models:
        record = _pascal(model.name)
        components["schemas"].update(_record_schemas(model))
        tag: Dict[str, Any] = {"name": model.name}
        if model.soft_delete:
            tag["x-kirak-soft-delete"] = True
        tags.append(tag)
        for op, method, template in surface.crud_operations:
            if op not in model.operations:
                continue
            path = template.replace("{model}", model.slug)
            paths.setdefault(path, {})[method.lower()] = _operation(model, op, method, record)

    if surface.graphql is not None:
        graphql = paths.get(surface.graphql.path, {}).get("post")
        if graphql is not None:
            graphql["description"] = (
                "One endpoint over every model: queries, aggregates, relationship joins and "
                "mutations (several in one request run in one transaction). Introspection is "
                "disabled; GET /docs describes the schema."
            )
            graphql["x-kirak-graphql"] = _graphql_extension(surface)
            graphql["x-kirak-filter-operators"] = list(_OPERATOR_MAP)
    return schema


def install_openapi(app: Any, build_surface: Any) -> None:
    """Replace app.openapi with the expanded document, built on first request and cached.
    build_surface is called then, after every router is mounted."""
    def openapi() -> Dict[str, Any]:
        if app.openapi_schema is None:
            app.openapi_schema = build_openapi(app, build_surface())
        return app.openapi_schema

    app.openapi_schema = None
    app.openapi = openapi

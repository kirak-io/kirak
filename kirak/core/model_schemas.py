# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
JSON Schemas of a model, from its models.json entry: its fields, its records, and the
params and the answer of each CRUD operation on it.

One source for every description of a model: openapi.json (kirak/docs/openapi.py), the
/docs surface (kirak/docs/surface.py) and the tools that run CRUD operations for AI agents
and MCP servers (operation_input_schema) all build from here.

Internal to Kirak: not part of the public API (docs/reference/api-stability.md),
so it may change in any release.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

from kirak.catalog.types import DESTRUCTIVE, READ, WRITE
from kirak.core.access import AccessPolicyEngine
from kirak.core.utils.query_builder import FILTER_OPERATORS
from kirak.core.utils.ids import is_uuid_id

# What each CRUD operation does, in the catalog's effect terms (kirak.catalog.types).
CRUD_EFFECTS = {
    "fetch": READ, "search": READ, "count": READ, "exists": READ,
    "create": WRITE, "update": WRITE, "upsert": WRITE, "restore": WRITE,
    "delete": DESTRUCTIVE, "destroy": DESTRUCTIVE,
}

# Kirak field type -> JSON Schema
FIELD_TYPES: Dict[str, Dict[str, Any]] = {
    "string": {"type": "string"},
    "text": {"type": "string"},
    "email": {"type": "string", "format": "email"},
    "uuid": {"type": "string", "format": "uuid"},
    "integer": {"type": "integer"},
    "float": {"type": "number"},
    "decimal": {"type": "number"},
    "boolean": {"type": "boolean"},
    "timestamp": {"type": "string", "format": "date-time"},
    "datetime": {"type": "string", "format": "date-time"},
    "date": {"type": "string", "format": "date"},
    "json": {},
    "file": {"type": "string", "description": "Stored file path or URL."},
    "image": {"type": "string", "description": "Stored image path or URL."},
    "multiselect": {"type": "array", "items": {"type": "string"}},
}

# Filter operator suffixes, without the leading "__": status__in, created_at__gte, ...
OPERATOR_SUFFIXES = tuple(op[2:] for op in FILTER_OPERATORS)
DEFAULT_LIMIT = 10

# One line per CRUD operation, {m} = the model: openapi.json summaries, tool descriptions.
OPERATION_SUMMARIES = {
    "fetch": "Fetch {m} records",
    "search": "Full-text search {m}",
    "count": "Count {m} records",
    "exists": "Check whether a matching {m} record exists",
    "create": "Create {m} record(s)",
    "update": "Update {m} records matching where",
    "upsert": "Insert or update the {m} record its key names",
    "delete": "Soft-delete {m} records",
    "destroy": "Permanently delete {m} records",
    "restore": "Restore soft-deleted {m} records",
}


@dataclass(frozen=True)
class FieldInfo:
    name: str
    type: str
    required: bool = False
    unique: bool = False
    searchable: bool = False
    primary_key: bool = False
    auto_increment: bool = False
    implicit: bool = False           # added by Kirak: id, created_at, updated_at, deleted_at
    max_length: Optional[int] = None
    enum: Optional[Tuple[Any, ...]] = None
    has_default: bool = False
    default: Any = None
    precision: Optional[int] = None
    scale: Optional[int] = None
    relationship: Optional[str] = None   # related model, for GraphQL joins
    write_only: bool = False             # access.fields gives it "read": [] (no role reads it)
    filled_on_create: bool = False       # set from the caller when left out: an owner or the tenant

    @property
    def read_only(self) -> bool:
        """Set by Kirak, never by a caller: create and update skip these fields
        (ModelManager.get_allowed_fields_for_role)."""
        return self.implicit or self.primary_key or self.auto_increment


def field_info(name: str, spec: Dict[str, Any], write_only: bool = False,
               filled_on_create: bool = False) -> FieldInfo:
    relationship = spec.get("relationship") or {}
    enum = spec.get("enum")
    return FieldInfo(
        name=name,
        type=str(spec.get("type", "string")),
        required=bool(spec.get("required")),
        unique=bool(spec.get("unique")),
        searchable=bool(spec.get("searchable")),
        primary_key=bool(spec.get("primary_key")),
        auto_increment=bool(spec.get("auto_increment")),
        max_length=spec.get("max_length"),
        enum=tuple(enum) if isinstance(enum, list) else None,
        has_default="default" in spec,
        default=spec.get("default"),
        precision=spec.get("precision"),
        scale=spec.get("scale"),
        relationship=relationship.get("model") if spec.get("foreign_key") else None,
        write_only=write_only,
        filled_on_create=filled_on_create,
    )


RENAMED_FROM = "renamed_from"


def renamed_from(field: Dict[str, Any]) -> List[str]:
    """The columns a field's "renamed_from" names, newest first; a single name may be a string.
    Only migration planning acts on it (kirak/cli/renames.py); the runtime ignores it."""
    marker = field.get(RENAMED_FROM)
    if isinstance(marker, str):
        return [marker]
    if isinstance(marker, list):
        return [name for name in marker if isinstance(name, str)]
    return []


def implicit_fields(declared: Dict[str, Any], soft_delete: bool, uuid_id: bool) -> List[FieldInfo]:
    """The columns Kirak adds to every table (graphql.py's _IMPLICIT_FIELDS, deleted_at with
    soft delete), unless the model declares them itself. id is an integer only with id_type "integer"."""
    implicit = [
        FieldInfo("id", "uuid" if uuid_id else "integer", primary_key=True,
                  auto_increment=not uuid_id, implicit=True),
        FieldInfo("created_at", "datetime", implicit=True),
        FieldInfo("updated_at", "datetime", implicit=True),
    ]
    if soft_delete:
        implicit.append(FieldInfo("deleted_at", "datetime", implicit=True))
    return [f for f in implicit if f.name not in declared]


def _filled_on_create(config: Dict[str, Any]) -> Set[str]:
    """The fields a create may leave out because Kirak sets them from the caller: the owner of a
    create rule ("user_id = {user_id}"), and a tenant model's tenant. A role whose own rule does
    not set the owner (an admin) is still told by the create itself when it is missing."""
    rules = (config.get("access") or {}).get("create") or []
    matches = (AccessPolicyEngine.SIMPLE_EQ_RE.match(str(rule.get("condition") or ""))
               for rule in rules if isinstance(rule, dict))
    return {match.group(1) for match in matches if match} | {AccessPolicyEngine._tenant_column(config)}


def model_fields(config: Dict[str, Any]) -> List[FieldInfo]:
    """Every field of a model: id first, then the declared fields, then the timestamps."""
    declared = config.get("schema") or {}
    implicit = implicit_fields(declared, bool(config.get("soft_delete")), is_uuid_id(config))
    field_access = (config.get("access") or {}).get("fields") or {}
    unreadable = {n for n, rule in field_access.items() if isinstance(rule, dict) and rule.get("read") == []}
    filled = _filled_on_create(config)
    return (
        [f for f in implicit if f.name == "id"]
        + [field_info(n, spec, n in unreadable, n in filled) for n, spec in declared.items() if isinstance(spec, dict)]
        + [f for f in implicit if f.name != "id"]
    )


def field_schema(field: FieldInfo) -> Dict[str, Any]:
    schema = dict(FIELD_TYPES.get(field.type, {"type": "string"}))
    if field.enum and field.type == "multiselect":  # the enum lists the items, not whole lists
        schema["items"] = {**schema["items"], "enum": list(field.enum)}
    elif field.enum:
        schema["enum"] = list(field.enum)
    if field.max_length:
        schema["maxLength"] = field.max_length
    if field.has_default:
        schema["default"] = field.default
    if field.precision is not None:
        schema["description"] = f"Precision {field.precision}, scale {field.scale or 0}."
    if field.read_only:
        schema["readOnly"] = True
    if field.write_only:
        schema["writeOnly"] = True
    if field.relationship:
        schema["x-kirak-relationship"] = {"model": field.relationship}
    return schema


def record_schemas(fields: List[FieldInfo]) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    """(record as returned, create body, update body) of a model."""
    readable = [f for f in fields if not f.write_only]
    writable = [f for f in fields if not f.read_only]
    record = {"type": "object", "properties": {f.name: field_schema(f) for f in readable}}
    create: Dict[str, Any] = {
        "type": "object",
        "properties": {f.name: field_schema(f) for f in writable},
    }
    required = [f.name for f in writable if f.required and not f.has_default and not f.filled_on_create]
    if required:
        create["required"] = required
    update = {"type": "object", "properties": {f.name: field_schema(f) for f in writable}}
    return record, create, update


# ---------------------------------------------------------------------------
# Operation params: what kirak.<operation>(model, params) takes
# ---------------------------------------------------------------------------

def _filter_value_schema(field: FieldInfo) -> Dict[str, Any]:
    schema = {k: v for k, v in field_schema(field).items() if k not in ("readOnly", "default", "writeOnly")}
    schema["description"] = f"{field.name} equals this value."
    return schema


def filters_schema(fields: List[FieldInfo]) -> Dict[str, Any]:
    """Filter keys: <field> for equality, <field>__<operator> for the others. Write-only
    fields (no role reads them) cannot be filtered on."""
    filterable = [f for f in fields if not f.write_only]
    names = "|".join(f.name for f in filterable)
    return {
        "properties": {f.name: _filter_value_schema(f) for f in filterable},
        "patternProperties": {
            f"^({names})__({'|'.join(OPERATOR_SUFFIXES)})$": {
                "description": "A filter with an operator: <field>__<operator>. in / not_in take a list, "
                               "between a [low, high] pair, is_null / is_not_null true.",
            },
        } if filterable else {},
    }


def _object(properties: Dict[str, Any], required: Optional[List[str]] = None,
            pattern_properties: Optional[Dict[str, Any]] = None, description: str = "") -> Dict[str, Any]:
    schema: Dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": False}
    if pattern_properties:
        schema["patternProperties"] = pattern_properties
    if required:
        schema["required"] = required
    if description:
        schema["description"] = description
    return schema


def _paging(fields: List[FieldInfo]) -> Dict[str, Any]:
    names = [f.name for f in fields if not f.write_only]
    return {
        "limit": {"type": "integer", "minimum": 1, "default": DEFAULT_LIMIT, "description": "Records per page."},
        "page": {"type": "integer", "minimum": 1, "description": "1-based page; wins over offset."},
        "offset": {"type": "integer", "minimum": 0, "description": "Records to skip."},
        "order_by": {"type": "string", "description": f"Field(s) to sort by, comma-separated: {', '.join(names)}."},
        "order": {"type": "string", "enum": ["ASC", "DESC"], "default": "ASC"},
        "select": {"type": "string", "description": "Comma-separated fields to return. Default: all."},
    }


def operation_input_schema(fields: List[FieldInfo], operation: str) -> Dict[str, Any]:
    """JSON Schema of the params dict a CRUD operation takes: {"where", "data", <options>}."""
    filters = filters_schema(fields)
    where = _object(filters["properties"], pattern_properties=filters["patternProperties"],
                    description="Which records: <field> for equality, <field>__<operator> for the others.")
    _, create, update = record_schemas(fields)
    # A tool call may set only the writable fields; openapi.json's bodies stay open.
    create = {**create, "additionalProperties": False}
    update = {**update, "additionalProperties": False}
    if operation in ("fetch", "search"):
        properties = {"where": where, **_paging(fields)}
        required = None
        if operation == "search":
            properties["search"] = {"type": "string", "description": "Text to search the searchable fields for."}
            required = ["search"]
        return _object(properties, required)
    if operation == "count":
        return _object({"where": where, "group_by": {
            "type": "string", "enum": [f.name for f in fields if not f.write_only],
            "description": "Count per value of this field.",
        }})
    if operation == "exists":
        return _object({"where": where}, ["where"])
    if operation == "create":
        return _object({"data": {"oneOf": [create, {"type": "array", "items": create}],
                                 "description": "One record, or a list for a bulk insert."}}, ["data"])
    if operation == "upsert":
        key = {**where, "description": "The row's key: the primary key, one unique field, or one unique index."}
        return _object({"where": key, "data": {**create, "description": "The other fields of the record."}},
                       ["where", "data"])
    if operation == "update":
        return _object({"where": where, "data": {**update, "description": "The fields to set."}}, ["where", "data"])
    if operation == "restore":
        return _object({"where": where, "data": {**update, "description": "Fields to set while restoring (optional)."}},
                       ["where"])
    if operation in ("delete", "destroy"):
        return _object({"where": where}, ["where"])
    raise ValueError(f"Unknown CRUD operation '{operation}'")


# ---------------------------------------------------------------------------
# Operation results: the `data` of each CRUD operation's answer
# ---------------------------------------------------------------------------

def _result(properties: Dict[str, Any], optional: Tuple[str, ...] = (), description: str = "") -> Dict[str, Any]:
    schema: Dict[str, Any] = {"type": "object", "required": [n for n in properties if n not in optional],
                              "properties": properties}
    if description:
        schema["description"] = description
    return schema


def _bulk_result(counted: str, ids: str, id_schema: Dict[str, Any]) -> Dict[str, Any]:
    failed = _result({"record": {"type": "object"}, "error": {"type": "string"}})
    return _result({
        counted: {"type": "integer"},
        ids: {"type": "array", "items": id_schema},
        "failed_count": {"type": "integer"},
        "failed_records": {"type": "array", "items": failed},
        "total_attempted": {"type": "integer"},
    }, description="When data is a list.")


def operation_result_schema(fields: List[FieldInfo], operation: str, record: Dict[str, Any]) -> Dict[str, Any]:
    """JSON Schema of the `data` a CRUD operation answers with, as kirak/core/operations/* builds it.
    record is the schema of one record, or a $ref to it."""
    count = {"type": "integer"}
    id_field = next(f for f in fields if f.name == "id")
    id_schema = {k: v for k, v in field_schema(id_field).items() if k != "readOnly"}
    if operation in ("fetch", "search"):
        return {"type": "array", "items": record}
    if operation == "count":
        return {"anyOf": [
            _result({"count": count}),
            {"type": "object", "additionalProperties": count,
             "description": "With group_by: how many records have each value of the field, at most 1000 values."},
        ]}
    if operation == "exists":
        return _result({"exists": {"type": "boolean"}})
    if operation == "create":
        return {"anyOf": [_result({"id": id_schema}), _bulk_result("inserted_count", "inserted_ids", id_schema)]}
    if operation == "update":
        changed = {"anyOf": [id_schema, {"type": "array", "items": id_schema}],
                   "description": "The id of the updated record; a list unless exactly one changed."}
        return {"anyOf": [_result({"updated_count": count, "id": changed}),
                          _bulk_result("updated_count", "updated_ids", id_schema)]}
    if operation == "upsert":
        return _result({"id": id_schema})
    if operation in ("delete", "destroy"):
        attempted = {"type": "integer", "description": "Only when id__in is the only filter: how many ids it had."}
        return _result({"deleted_count": count, "total_attempted": attempted}, optional=("total_attempted",))
    if operation == "restore":
        return _result({"restored_count": count})
    raise ValueError(f"Unknown CRUD operation '{operation}'")

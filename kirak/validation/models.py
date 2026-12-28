# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Checks of models.json (or a models/ directory): every problem, not just the first.

Startup runs check_models() through kirak.core.models_schema.validate_models_config();
`kirak validate` runs it with extra=True, which adds checks startup does not make
(relationship targets, decimal scale) -- so validate is never more lenient than startup.
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Mapping, Optional

from kirak import schemas
from kirak.core.problems import Problem, error, warning
from kirak.core.utils.model_manager import SEARCHABLE_TYPES
from kirak.core.utils.query_builder import OR_RESERVED_NAMES
from kirak.core.utils.ids import is_uuid_id

MODELS_FILE = "models.json"

PASSWORD_TYPE_UNSUPPORTED = "password_type_unsupported"
RESERVED_FIELD = "reserved_field"
RATE_LIMIT_SHAPE = "rate_limit_shape"
ACCESS_CONDITION_FIELD = "access_condition_field"
RELATIONSHIP_TARGET_MISSING = "relationship_target_missing"
RELATIONSHIP_TYPE_MISMATCH = "relationship_type_mismatch"
SCALE_EXCEEDS_PRECISION = "scale_exceeds_precision"
SEARCHABLE_IGNORED = "searchable_ignored"
INDEX_UNKNOWN_COLUMN = "index_unknown_column"
INDEX_MISSING = "index_missing"
DEFAULT_TYPE_MISMATCH = "default_type_mismatch"
RENAMED_FROM_CONFLICT = "renamed_from_conflict"
DUPLICATE_ACCESS_RULE = "duplicate_access_rule"
TENANT_COLUMN_INVALID = "tenant_column_invalid"
TENANT_TYPE_MISMATCH = "tenant_type_mismatch"
TENANT_UNIQUE_FIELD = "tenant_unique_field"
TENANT_TABLE_DUPLICATE = "tenant_table_duplicate"
TENANT_TABLE_CREATE_RULE = "tenant_table_create_rule"
TENANT_TABLE_UPSERT_RULE = "tenant_table_upsert_rule"
TENANT_TABLE_SYSTEM_FETCH = "tenant_table_system_fetch"
TENANT_TABLE_RESTORE_RULE = "tenant_table_restore_rule"

PASSWORD_TYPE = "password"

# Types a tenant column may have; a uuid or uuid7 id counts as uuid.
TENANT_TYPES = ("integer", "uuid", "string")
# The membership table's tenant_id takes the type of the app's tenant columns, so it is not compared.
_UNCOMPARED_TENANT_MODELS = frozenset({"auth_tenant_members"})

# Kirak adds these to every model.
RESERVED_FIELDS = {"id", "created_at", "updated_at", "deleted_at"}

_RL_FLAT_KEYS = {"max_requests", "window_seconds", "per"}

# The column of each clause in a condition that passed the safe grammar.
_CONDITION_COLUMN_RE = re.compile(r"([a-zA-Z_]\w*)\s*(?:IS\b|!=|<>|<=|>=|=|<|>|LIKE\b)", re.IGNORECASE)


def schema_code(validator: str) -> str:
    """Problem code of a JSON Schema failure: schema_<keyword>, snake_case."""
    snake = "".join(f"_{c.lower()}" if c.isupper() else c for c in validator)
    return f"schema_{snake}"


def rate_limit_shape_error(model_name: str, rate_limit: dict) -> str:
    """The problem with a model's rate_limit block, or "" when it is valid.

    A block is either flat (max_requests, window_seconds, per), per-operation (default or an
    operation name -> a flat sub-config), or just {"enabled": false}. Mixing the two shapes, or a
    flat block with no max_requests, would otherwise be applied partly or not at all.
    """
    flat = _RL_FLAT_KEYS & rate_limit.keys()
    per_operation = rate_limit.keys() - _RL_FLAT_KEYS - {"enabled"}
    if flat and per_operation:
        return (
            f"Model '{model_name}' rate_limit mixes the flat form ({', '.join(sorted(flat))}) with the "
            f"per-operation form ({', '.join(sorted(per_operation))}). Use one of them."
        )
    if flat and "max_requests" not in rate_limit:
        return f"Model '{model_name}' rate_limit sets {', '.join(sorted(flat))} without max_requests."
    for operation in per_operation:
        if "max_requests" not in rate_limit[operation]:
            return f"Model '{model_name}' rate_limit.{operation} needs max_requests."
    return ""


def _file_of(model_name: str, files: Optional[Dict[str, str]]) -> str:
    if files is None:
        return MODELS_FILE
    return files.get(model_name, MODELS_FILE)


def _password_and_reserved(models: Dict[str, Any], files) -> List[Problem]:
    problems = []
    for model_name, config in models.items():
        if not isinstance(config, dict):
            continue
        file = _file_of(model_name, files)
        fields = config.get("schema", {})
        for field_name in _password_fields(fields):
            problems.append(error(PASSWORD_TYPE_UNSUPPORTED, (
                f"Field '{field_name}' of model '{model_name}' has type 'password', which Kirak does not "
                "have. For a secret, use type 'string', hide it with access.fields (\"read\": []) and "
                "hash the value in a before_create / before_update hook."
            ), file, f"{model_name}.schema.{field_name}.type"))
        reserved = RESERVED_FIELDS & set(fields) if isinstance(fields, dict) else set()
        if reserved:
            problems.append(error(RESERVED_FIELD, (
                f"Model '{model_name}' schema contains reserved implicit fields: {sorted(reserved)}. "
                "Remove them -- Kirak manages id/created_at/updated_at/deleted_at automatically."
            ), file, f"{model_name}.schema"))
        filter_words = [name for name in OR_RESERVED_NAMES if isinstance(fields, dict) and name in fields]
        if filter_words:
            problems.append(error(RESERVED_FIELD, (
                f"Model '{model_name}' schema uses reserved filter names: {filter_words}. "
                "Rename them -- 'or' and 'or_groups' are filter keys in GraphQL and REST."
            ), file, f"{model_name}.schema"))
    return problems


def _password_fields(fields: Any) -> List[str]:
    if not isinstance(fields, dict):
        return []
    return [n for n, spec in fields.items() if isinstance(spec, dict) and spec.get("type") == PASSWORD_TYPE]


def _schema_problems(models: Dict[str, Any], files) -> List[Problem]:
    problems = []
    errors = sorted(schemas.iter_errors("models", models), key=lambda e: list(map(str, e.absolute_path)))
    for e in errors:
        if e.validator == "enum" and e.instance == PASSWORD_TYPE and list(e.absolute_path)[-1:] == ["type"]:
            continue  # reported as PASSWORD_TYPE_UNSUPPORTED, with the replacement
        path = schemas.error_path(e)
        model_name = str(e.absolute_path[0]) if e.absolute_path else ""
        message = f"Invalid models.json: {e.message} at path '{path}'"
        if e.validator == "minProperties" and list(e.absolute_path) == [model_name, "schema"]:
            message = f"Model '{model_name}' has no fields. Add at least one to its 'schema'."
        problems.append(error(
            schema_code(e.validator),
            message,
            _file_of(model_name, files),
            "" if path == "root" else path,
        ))
    return problems


def _condition_field_problems(model_name: str, config: Dict[str, Any], file: str) -> List[Problem]:
    """A condition on a column the table does not have passes the grammar but fails every
    request with a database error."""
    from kirak.core.access import AccessPolicyEngine
    from kirak.core.model_schemas import implicit_fields

    declared = config.get("schema") or {}
    implicit = implicit_fields(declared, bool(config.get("soft_delete")), is_uuid_id(config))
    columns = set(declared) | {f.name for f in implicit}
    problems = []
    for operation, rules in (config.get("access") or {}).items():
        if not isinstance(rules, list):
            continue
        for rule in rules:
            condition = rule.get("condition") or ""
            if not AccessPolicyEngine.validate_condition(condition):
                continue
            unknown = sorted({c for c in _CONDITION_COLUMN_RE.findall(condition) if c not in columns})
            if not unknown:
                continue
            problems.append(error(ACCESS_CONDITION_FIELD, (
                f"Model '{model_name}', operation '{operation}', role '{rule.get('role', '?')}': the condition "
                f"'{condition}' uses {', '.join(repr(c) for c in unknown)}, which "
                f"{'is not a field' if len(unknown) == 1 else 'are not fields'} of the model."
            ), file, f"{model_name}.access.{operation}"))
    return problems


def _meaning(models: Dict[str, Any], strict_access: bool, files) -> List[Problem]:
    problems = []
    for model_name, config in models.items():
        rate_limit = config.get("rate_limit")
        if rate_limit:
            message = rate_limit_shape_error(model_name, rate_limit)
            if message:
                problems.append(error(RATE_LIMIT_SHAPE, message, _file_of(model_name, files), f"{model_name}.rate_limit"))
        problems.extend(_condition_field_problems(model_name, config, _file_of(model_name, files)))
        problems.extend(_duplicate_rule_problems(model_name, config, _file_of(model_name, files)))

    from kirak.core.access import AccessPolicyEngine
    code, message = AccessPolicyEngine.access_config_problem(models, strict_mode=strict_access)
    if code:
        problems.append(error(code, message, MODELS_FILE if files is None else ""))
    return problems


_STRING_TYPES = ("string", "text", "email", "file", "image", "uuid", "date", "datetime", "timestamp")


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _default_fits(field_type: str, default: Any) -> bool:
    """Whether a field's default is a value of its type; any value fits a json field."""
    if default is None or field_type == "json":
        return True
    if field_type in _STRING_TYPES:
        return isinstance(default, str)
    if field_type == "integer":
        return isinstance(default, int) and not isinstance(default, bool)
    if field_type == "float":
        return _is_number(default)
    if field_type == "decimal":
        return _is_number(default) or isinstance(default, str)
    if field_type == "boolean":
        return isinstance(default, bool)
    if field_type == "multiselect":
        return isinstance(default, list) and all(isinstance(item, str) for item in default)
    return True


def _renamed_from_problems(model_name: str, config: Dict[str, Any], file: str) -> List[Problem]:
    """A 'renamed_from' a migration could not act on. It names a column the database used to
    have, so naming a field the model still declares, or naming one column from two fields,
    leaves it unclear which column holds the data."""
    from kirak.core.model_schemas import RENAMED_FROM, renamed_from

    schema = config.get("schema") or {}
    problems: List[Problem] = []
    claimed: Dict[str, str] = {}
    for field_name, field in schema.items():
        if not isinstance(field, dict):
            continue
        path = f"{model_name}.schema.{field_name}.{RENAMED_FROM}"
        for old in renamed_from(field):
            if old in schema:
                problems.append(error(RENAMED_FROM_CONFLICT, (
                    f"Field '{field_name}' of model '{model_name}' is renamed from '{old}', but the model "
                    f"still declares '{old}'. A field is renamed from a column the model no longer has."
                ), file, path))
            if old in RESERVED_FIELDS:
                problems.append(error(RENAMED_FROM_CONFLICT, (
                    f"Field '{field_name}' of model '{model_name}' is renamed from '{old}', which Kirak adds "
                    f"to every model and no model may rename."
                ), file, path))
            first = claimed.get(old)
            if first is not None:
                problems.append(error(RENAMED_FROM_CONFLICT, (
                    f"Fields '{first}' and '{field_name}' of model '{model_name}' are both renamed from "
                    f"'{old}'. Only one field can hold that column's data."
                ), file, path))
                continue
            claimed[old] = field_name
    return problems


def _related_type(relationship: dict, targets: Mapping[str, Any]) -> Optional[str]:
    """The type of the field a relationship points to, or None when it cannot be told (an unknown
    model or field, reported by other checks)."""
    target = targets.get(relationship.get("model"))
    if not isinstance(target, dict):
        return None
    key = relationship.get("foreign_key")
    if key == "id":
        return "uuid" if is_uuid_id(target) else "integer"
    target_field = (target.get("schema") or {}).get(key)
    if not isinstance(target_field, dict):
        return None
    return target_field.get("type", "string")


def _relationship_type_problem(model_name: str, field_name: str, field: dict,
                               targets: Mapping[str, Any], file: str) -> Optional[Problem]:
    relationship = field.get("relationship")
    if not isinstance(relationship, dict):
        return None
    related_type = _related_type(relationship, targets)
    # The relationship is a SQL JOIN: PostgreSQL compares a UUID column only with a UUID column.
    if related_type is None or field.get("type", "string") == related_type:
        return None
    return error(RELATIONSHIP_TYPE_MISMATCH, (
        f"Field '{field_name}' of model '{model_name}' has type '{field.get('type', 'string')}' but relates to "
        f"'{relationship.get('model')}.{relationship.get('foreign_key')}', which is a {related_type}: its column "
        f"cannot hold the related values. Give it type '{related_type}'."
    ), file, f"{model_name}.schema.{field_name}.type")


def _duplicate_rule_problems(model_name: str, config: Dict[str, Any], file: str) -> List[Problem]:
    """Core applies one rule per role per operation (the first for a named role, the last for
    "*"), so a second rule for the same role is silently ignored."""
    problems = []
    for operation, rules in (config.get("access") or {}).items():
        if not isinstance(rules, list):
            continue
        roles = [rule.get("role") for rule in rules]
        for role in sorted({r for r in roles if roles.count(r) > 1}):
            problems.append(error(DUPLICATE_ACCESS_RULE, (
                f"Model '{model_name}', operation '{operation}' has {roles.count(role)} rules for role "
                f"'{role}'. Core applies only one rule per role, so the others are ignored. Keep one rule "
                f"for the role and join its conditions with OR; to treat tenant roles differently, use "
                f"tenant_roles or a before_* hook."
            ), file, f"{model_name}.access.{operation}"))
    return problems


def _is_tenant_table(config: Dict[str, Any]) -> bool:
    return isinstance(config.get("tenant"), dict)


def _tenant_column_problem(model_name: str, config: Dict[str, Any], file: str) -> Optional[Problem]:
    """The tenant column must be a declared field, required, and indexed (an index led by it, or a
    foreign key): every read of the model filters on it."""
    column = config["tenant"]
    field = (config.get("schema") or {}).get(column)
    path = f"{model_name}.tenant"
    if not isinstance(field, dict):
        return error(TENANT_COLUMN_INVALID, (
            f"Model '{model_name}' has tenant '{column}', which is not a field of its schema. Declare it."
        ), file, path)
    if field.get("required") is not True:
        return error(TENANT_COLUMN_INVALID, (
            f"Model '{model_name}': the tenant column '{column}' must be required: true; every row "
            f"belongs to one tenant."
        ), file, f"{model_name}.schema.{column}.required")
    indexed = any((entry.get("columns") or [None])[0] == column for entry in config.get("indexes") or [])
    if indexed or field.get("foreign_key") is True:
        return None
    return error(TENANT_COLUMN_INVALID, (
        f"Model '{model_name}': the tenant column '{column}' is not indexed, and every read filters on "
        f"it. Add an index whose first column is '{column}', or mark it foreign_key: true."
    ), file, path)


def _tenant_type(config: Dict[str, Any]) -> Optional[str]:
    """The type of a tenant model's tenant column, or None when it names no field."""
    if _is_tenant_table(config):
        return "uuid" if is_uuid_id(config) else "integer"
    field = (config.get("schema") or {}).get(config["tenant"])
    if not isinstance(field, dict):
        return None
    return field.get("type", "string")


def _tenant_type_problems(tenant_models: Dict[str, Any], files) -> List[Problem]:
    """One membership list is compared with every tenant column, so they share one type."""
    problems = []
    types: Dict[str, str] = {}
    for model_name, config in tenant_models.items():
        if model_name in _UNCOMPARED_TENANT_MODELS:
            continue
        tenant_type = _tenant_type(config)
        if tenant_type is None:
            continue
        if tenant_type not in TENANT_TYPES:
            problems.append(error(TENANT_TYPE_MISMATCH, (
                f"Model '{model_name}': its tenant column has type '{tenant_type}'. A tenant column is "
                f"{', '.join(TENANT_TYPES)}."
            ), _file_of(model_name, files), f"{model_name}.tenant"))
            continue
        types[model_name] = tenant_type
    if len(set(types.values())) > 1:
        listing = ", ".join(f"{name} ({kind})" for name, kind in sorted(types.items()))
        problems.append(error(TENANT_TYPE_MISMATCH, (
            f"Tenant columns have different types: {listing}. Every tenant column, and the id of the "
            f"tenant table, must have the same type."
        ), MODELS_FILE if files is None else ""))
    return problems


def _tenant_unique_problems(model_name: str, config: Dict[str, Any], strict_access: bool,
                            file: str) -> List[Problem]:
    """A field unique across the table tells a caller that a value exists in another tenant, and
    stops two tenants holding the same value."""
    column = config["tenant"]
    report = error if strict_access else warning
    problems = []
    for field_name, field in (config.get("schema") or {}).items():
        if field_name == column or not isinstance(field, dict) or field.get("unique") is not True:
            continue
        problems.append(report(TENANT_UNIQUE_FIELD, (
            f"Field '{field_name}' of tenant model '{model_name}' is unique across all tenants: a "
            f"duplicate tells the caller the value exists in another tenant. For uniqueness per tenant, "
            f"drop unique and add an index {{\"columns\": [\"{column}\", \"{field_name}\"], \"unique\": true}}."
        ), file, f"{model_name}.schema.{field_name}.unique"))
    return problems


def _tenant_table_problems(model_name: str, config: Dict[str, Any], file: str) -> List[Problem]:
    """Rules of the tenant table that Core cannot honour."""
    from kirak.core.access import AccessPolicyEngine
    from kirak.core.access_levels import SYSTEM_ROLE

    access = config.get("access") or {}
    problems = []
    for rule in access.get("create") or []:
        if rule.get("condition") or "tenant_roles" in rule:
            problems.append(error(TENANT_TABLE_CREATE_RULE, (
                f"Tenant table '{model_name}', create rule for role '{rule.get('role')}': a create rule of "
                f"the tenant table has no condition and no tenant_roles; the new tenant is in no one's "
                f"list yet. Limit tenant creation in a before_create hook."
            ), file, f"{model_name}.access.create"))
    for rule in access.get("upsert") or []:
        if rule.get("role") != SYSTEM_ROLE:
            problems.append(error(TENANT_TABLE_UPSERT_RULE, (
                f"Tenant table '{model_name}' has an upsert rule for role '{rule.get('role')}': only "
                f"system may upsert the tenant table. Use create and update."
            ), file, f"{model_name}.access.upsert"))
    system_rule = AccessPolicyEngine._find_rule(access.get("fetch") or [], SYSTEM_ROLE)
    if system_rule is None or system_rule.get("condition"):
        # A condition is refused too: system has no claims, so it would match no tenant and
        # every caller's membership lookup would fail.
        problems.append(error(TENANT_TABLE_SYSTEM_FETCH, (
            f"Tenant table '{model_name}' has no fetch rule system can use: Core reads it as system to "
            f"find each caller's tenants. Add {{\"role\": \"system\"}} to access.fetch, or give the "
            f"\"*\" rule no condition."
        ), file, f"{model_name}.access.fetch"))
    for rule in access.get("restore") or []:
        if rule.get("role") in (SYSTEM_ROLE, "*"):
            continue
        problems.append(warning(TENANT_TABLE_RESTORE_RULE, (
            f"Tenant table '{model_name}' has a restore rule for role '{rule.get('role')}', which can "
            f"never match: a soft-deleted tenant is in no caller's tenant list. Restore tenants as system."
        ), file, f"{model_name}.access.restore"))
    return problems


def _tenant_problems(models: Dict[str, Any], strict_access: bool, files) -> List[Problem]:
    tenant_models = {name: config for name, config in models.items() if config.get("tenant") is not None}
    tables = sorted(name for name, config in tenant_models.items() if _is_tenant_table(config))
    problems = []
    if len(tables) > 1:
        problems.append(error(TENANT_TABLE_DUPLICATE, (
            f"Models {', '.join(repr(t) for t in tables)} are all declared the tenant table "
            f"(\"tenant\": {{\"self\": true, ...}}). An app has at most one."
        ), MODELS_FILE if files is None else ""))
    for model_name, config in tenant_models.items():
        file = _file_of(model_name, files)
        if _is_tenant_table(config):
            problems.extend(_tenant_table_problems(model_name, config, file))
            continue
        column_problem = _tenant_column_problem(model_name, config, file)
        if column_problem:
            problems.append(column_problem)
        problems.extend(_tenant_unique_problems(model_name, config, strict_access, file))
    problems.extend(_tenant_type_problems(tenant_models, files))
    return problems


def _extra(models: Dict[str, Any], known_models: Mapping[str, Any], files,
           strict_access: bool = False) -> List[Problem]:
    """Checks startup does not make: they catch mistakes that only fail at request time."""
    known = set(models) | set(known_models)
    targets = {**known_models, **models}
    problems = []
    for model_name, config in models.items():
        for field_name, field in (config.get("schema") or {}).items():
            path = f"{model_name}.schema.{field_name}"
            relationship = field.get("relationship")
            if isinstance(relationship, dict) and relationship.get("model") not in known:
                problems.append(error(RELATIONSHIP_TARGET_MISSING, (
                    f"Field '{field_name}' of model '{model_name}' relates to model "
                    f"'{relationship.get('model')}', which does not exist."
                ), _file_of(model_name, files), f"{path}.relationship.model"))
            mismatch = _relationship_type_problem(model_name, field_name, field, targets, _file_of(model_name, files))
            if mismatch:
                problems.append(mismatch)
            field_type = field.get("type", "string")
            if field.get("searchable") and field_type not in SEARCHABLE_TYPES:
                problems.append(warning(SEARCHABLE_IGNORED, (
                    f"Field '{field_name}' of model '{model_name}' is searchable but has type '{field_type}': "
                    f"search only matches {', '.join(SEARCHABLE_TYPES)} fields, so it is ignored."
                ), _file_of(model_name, files), f"{path}.searchable"))
            if not _default_fits(field_type, field.get("default")):
                problems.append(error(DEFAULT_TYPE_MISMATCH, (
                    f"Field '{field_name}' of model '{model_name}' has type '{field_type}' but its default "
                    f"{json.dumps(field.get('default'))} is not a {field_type} value."
                ), _file_of(model_name, files), f"{path}.default"))
            precision, scale = field.get("precision"), field.get("scale")
            if isinstance(precision, int) and isinstance(scale, int) and scale > precision:
                problems.append(error(SCALE_EXCEEDS_PRECISION, (
                    f"Field '{field_name}' of model '{model_name}': scale ({scale}) must not exceed "
                    f"precision ({precision})."
                ), _file_of(model_name, files), f"{path}.scale"))
        problems.extend(_renamed_from_problems(model_name, config, _file_of(model_name, files)))
        from kirak.core.model_schemas import implicit_fields
        declared = config.get("schema") or {}
        implicit = implicit_fields(declared, bool(config.get("soft_delete")), is_uuid_id(config))
        columns = set(declared) | {f.name for f in implicit}
        indexes = config.get("indexes") or []
        for i, entry in enumerate(indexes):
            for col in (entry.get("columns") or []):
                if col not in columns:
                    problems.append(error(INDEX_UNKNOWN_COLUMN, (
                        f"Model '{model_name}', indexes[{i}]: column '{col}' is not a field of the model."
                    ), _file_of(model_name, files), f"{model_name}.indexes.{i}.columns"))
        if not indexes:
            problems.append(error(INDEX_MISSING, (
                f"Model '{model_name}' defines no indexes. A query on an unindexed column scans the "
                "whole table -- on D1 that is billed per row read. Add at least one entry to 'indexes' "
                "(the primary key and unique fields are already indexed and do not count)."
            ), _file_of(model_name, files), f"{model_name}.indexes"))
    problems.extend(_tenant_problems(models, strict_access, files))
    return problems


def check_models(
    models: Dict[str, Any],
    strict_access: bool = False,
    *,
    extra: bool = False,
    known_models: Optional[Mapping[str, Any]] = None,
    files: Optional[Dict[str, str]] = None,
) -> List[Problem]:
    """Every problem in a models config.

    extra: also run the checks startup does not make. known_models: name -> config of the models
    defined elsewhere (built-in auth and module models) that relationships may point to.
    files: model name -> file it came from (models/ directory layout).
    """
    problems = _password_and_reserved(models, files)
    structure = _schema_problems(models, files)
    problems.extend(structure)
    if structure:
        # The remaining checks assume a well-formed config.
        return problems
    problems.extend(_meaning(models, strict_access, files))
    if extra:
        problems.extend(_extra(models, known_models or {}, files, strict_access))
    return problems

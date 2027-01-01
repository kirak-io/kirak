# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
A module operation's params checked against its catalog spec (kirak.catalog OperationSpec)
before the operation runs, so REST, Python, MCP and agent callers get the same 400 for a
missing, wrongly typed, unknown or not allowed key -- and the catalog cannot describe
params the code does not take.

Kirak's own keys are not caller parameters and are not checked: FRAMEWORK_KEYS, and every
key starting with "_" (the caller, deferred tool results, a resumed run's conversation).

Internal to Kirak: not part of the public API (docs/reference/api-stability.md),
so it may change in any release.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Dict, List, Mapping

from kirak.catalog.types import ARRAY, BOOLEAN, INTEGER, NUMBER, OBJECT, STRING, OperationSpec
from kirak.core.exceptions import ValidationError

FRAMEWORK_KEYS = frozenset({"request", "background_tasks", "deps", "message", "extra_context"})
# A required param satisfied by another key: the AI operations' "message", payments.webhook's
# "provider".
ALIASES = {"prompt": "message", "service": "provider"}
BINARY = "binary"
# As many as the REST body check lists (kirak_instance.py).
MAX_FIELDS = 20

REQUIRED = "required"
WRONG_TYPE = "type"
NOT_ALLOWED = "enum"
UNKNOWN = "unknown"

_TYPE_NAMES = {STRING: "a string", INTEGER: "an integer", NUMBER: "a number", BOOLEAN: "true or false",
               ARRAY: "an array", OBJECT: "an object"}


def _framework(key: str) -> bool:
    return key in FRAMEWORK_KEYS or key.startswith("_")


def _type_ok(kind: str, value: Any) -> bool:
    if kind == STRING:
        # A number too: ids are often integers (user_id), and query strings arrive coerced
        # to numbers (BaseModule.process_request).
        return isinstance(value, (str, int, float, Decimal)) and not isinstance(value, bool)
    if kind == INTEGER:
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == NUMBER:
        return isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)
    if kind == BOOLEAN:
        return isinstance(value, bool)
    if kind == ARRAY:
        return isinstance(value, (list, tuple))
    if kind == OBJECT:
        return isinstance(value, Mapping)
    return True


def param_errors(spec: OperationSpec, params: Mapping[str, Any]) -> List[Dict[str, str]]:
    """Each problem as {"field", "code", "message"}, in the order of the spec, then unknown keys."""
    errors = []
    declared = {param.name for param in spec.params}
    for param in spec.params:
        value = params.get(param.name)
        if value is None:
            alias = ALIASES.get(param.name)
            if param.required and not (alias and params.get(alias) is not None):
                errors.append({"field": param.name, "code": REQUIRED, "message": f"'{param.name}' is required"})
            continue
        if param.format == BINARY:
            continue
        if param.or_boolean and isinstance(value, bool):
            continue
        if not _type_ok(param.type, value):
            errors.append({"field": param.name, "code": WRONG_TYPE,
                           "message": f"'{param.name}' must be {_TYPE_NAMES.get(param.type, param.type)}"})
            continue
        if param.enum and value not in param.enum:
            errors.append({"field": param.name, "code": NOT_ALLOWED,
                           "message": f"'{param.name}' must be one of: {', '.join(param.enum)}"})
    for key in params if not spec.additional_params else ():
        if key not in declared and not _framework(str(key)):
            errors.append({"field": str(key), "code": UNKNOWN, "message": f"'{key}' is not a parameter of '{spec.name}'"})
    return errors


def check_params(module: str, spec: OperationSpec, params: Any) -> None:
    """Raise ValidationError (400 VALIDATION_ERROR; details.fields, and details.field the first
    one, as modules' own checks report it) when params break the spec."""
    if not isinstance(params, Mapping):
        return
    errors = param_errors(spec, params)
    if not errors:
        return
    names = ", ".join(e["field"] for e in errors[:3]) + (", ..." if len(errors) > 3 else "")
    raise ValidationError(f"Invalid params for {module}.{spec.name}: {names}", field=errors[0]["field"],
                          details={"fields": errors[:MAX_FIELDS]})

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Tool declarations: the "tools" map a config file uses to offer Kirak operations to a model.

    "tools": {
      "orders_fetch": {"operation": "orders.fetch"},
      "refund": {"operation": "payments.refund_payment", "requires_confirmation": true}
    }

Each key is the tool name the model sees; "operation" names the Kirak operation to run:
"<model>.<operation>" (a CRUD operation on one of the app's models), "<module>.<operation>"
(a module operation from kirak.catalog), or "graphql" (a fixed GraphQL query with
model-supplied variables). The shape is kirak/schemas/tools.schema.json; a file offering
tools $refs it. MCP server files and agent files use it. This module holds what both need:
reading a file without losing duplicate keys, turning the map into declarations, and
checking every operation reference against the app.

Internal to Kirak: not part of the public API (docs/reference/api-stability.md),
so it may change in any release.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from kirak.catalog.assemble import find_operation, params_schema
from kirak.catalog.specs import MODULES_BY_NAME
from kirak.catalog.specs.core import CRUD_OPERATIONS
from kirak.catalog.types import DESTRUCTIVE, WRITE
from kirak.core.problems import Problem, error, warning

UNKNOWN_TOOL_REF = "unknown_tool_ref"
AMBIGUOUS_TOOL_REF = "ambiguous_tool_ref"
UNKNOWN_TOOL_OPERATION = "unknown_tool_operation"
TOOL_MODULE_NOT_ENABLED = "tool_module_not_enabled"
TOOL_NOT_CALLABLE = "tool_not_callable"
DUPLICATE_TOOL_NAME = "duplicate_tool_name"
FIXED_PARAMS_OVERLAP = "fixed_params_overlap"
UNBOUND_INTEGRATION_TOOL = "unbound_integration_tool"
GRAPHQL_FIXED_QUERY_MISSING = "graphql_fixed_query_missing"
GRAPHQL_FIXED_QUERY_INVALID = "graphql_fixed_query_invalid"
GRAPHQL_MUTATION_REQUIRES_CONFIRMATION = "graphql_mutation_requires_confirmation"
INVALID_TOOL_OUTPUT = "invalid_tool_output"

ALWAYS_ENABLED = frozenset(m.name for m in MODULES_BY_NAME.values() if m.always_enabled)
# CRUD operations a model offers only with soft_delete: true (they answer 403 otherwise).
SOFT_DELETE_OPERATIONS = ("delete", "restore")

MODEL = "model"
MODULE = "module"
GRAPHQL = "graphql"

_INTEGRATION_METHOD_OPS = frozenset(("get", "post", "put", "patch", "delete"))


@dataclass(frozen=True)
class ToolDeclaration:
    """One entry of a tools map."""

    name: str                                  # the map key: tool name the model sees
    operation: str                             # "orders.fetch", "payments.refund_payment", "graphql"
    description: Optional[str] = None
    requires_confirmation: Optional[bool] = None  # None = derive from effect at build time
    timeout: Optional[float] = None
    fixed: Optional[Dict[str, Any]] = None
    params: Optional[Dict[str, Any]] = None
    output: Optional[Dict[str, Any]] = None    # JSON Schema of the result's data (MCP server files)

    @property
    def owner(self) -> str:
        return self.operation.split(".", 1)[0]

    @property
    def action(self) -> str:
        parts = self.operation.split(".", 1)
        return parts[1] if len(parts) > 1 else self.operation


def _reject_duplicate_keys(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    seen: Dict[str, Any] = {}
    for key, value in pairs:
        if key in seen:
            raise ValueError(f"duplicate key '{key}'")
        seen[key] = value
    return seen


def loads_config(text: str) -> Any:
    """json.loads that raises ValueError on a duplicate key. Plain json keeps the last one
    silently, which would drop a tool (and its requires_confirmation) without a word."""
    return json.loads(text, object_pairs_hook=_reject_duplicate_keys)


def parse_tools(tools: Mapping[str, Any]) -> List[ToolDeclaration]:
    """Declarations from a tools map that passed tools.schema.json, in file order."""
    return [
        ToolDeclaration(
            name=name,
            operation=options["operation"],
            description=options.get("description"),
            requires_confirmation=options.get("requires_confirmation"),
            timeout=options.get("timeout"),
            fixed=options.get("fixed"),
            params=options.get("params"),
            output=options.get("output"),
        )
        for name, options in tools.items()
    ]


def _model_offers(config: Mapping[str, Any], action: str) -> bool:
    """Whether a model offers a CRUD operation: delete and restore need soft delete, search
    a searchable field."""
    if action not in CRUD_OPERATIONS:
        return False
    if action in SOFT_DELETE_OPERATIONS:
        return bool(config.get("soft_delete"))
    if action == "search":
        schema = config.get("schema") or {}
        return any(isinstance(f, dict) and f.get("searchable") for f in schema.values())
    return True


def _ref_problem(
    tool: ToolDeclaration,
    models: Mapping[str, Any],
    modules: Iterable[str],
) -> Optional[Tuple[str, str]]:
    """(code, message) for an operation that cannot be called, or None."""
    # graphql kind
    if tool.operation == GRAPHQL:
        fixed = tool.fixed or {}
        query = fixed.get("query")
        if not isinstance(query, str) or not query.strip():
            return GRAPHQL_FIXED_QUERY_MISSING, "a 'graphql' tool requires fixed.query (the document to run)"
        try:
            from graphql import parse as _gql_parse, OperationType
            from graphql.language.ast import OperationDefinitionNode
            ast = _gql_parse(query)
            is_mutation = any(
                isinstance(d, OperationDefinitionNode) and d.operation == OperationType.MUTATION
                for d in ast.definitions
            )
            if is_mutation and tool.requires_confirmation is not True:
                return GRAPHQL_MUTATION_REQUIRES_CONFIRMATION, (
                    "a 'graphql' mutation tool needs 'requires_confirmation': true"
                )
        except Exception as exc:
            return GRAPHQL_FIXED_QUERY_INVALID, f"fixed.query is not valid GraphQL: {exc}"
        return None

    owner, action = tool.owner, tool.action
    is_model = owner in models
    is_module = owner in MODULES_BY_NAME
    if is_model and is_module:
        return AMBIGUOUS_TOOL_REF, f"'{owner}' is both a model and a module; rename the model"
    if is_model:
        if not _model_offers(models[owner] or {}, action):
            return UNKNOWN_TOOL_OPERATION, f"model '{owner}' has no operation '{action}'"
        return None
    if not is_module:
        return UNKNOWN_TOOL_REF, f"'{owner}' is neither a model nor a module"
    if owner not in set(modules) | ALWAYS_ENABLED:
        return TOOL_MODULE_NOT_ENABLED, f"module '{owner}' is not enabled in kirak.json"
    spec = find_operation(tool.operation)
    if spec is None:
        return UNKNOWN_TOOL_OPERATION, f"module '{owner}' has no operation '{action}'"
    if not spec.tool_safe:
        return TOOL_NOT_CALLABLE, f"'{tool.operation}' cannot be a tool: it handles credentials or is not called with JSON arguments"
    # fixed/params overlap
    overlap = set(tool.fixed or {}) & set(tool.params or {})
    if overlap:
        return FIXED_PARAMS_OVERLAP, f"keys cannot appear in both fixed and params: {', '.join(sorted(overlap))}"
    # unbound integrations method tools
    if owner == "integrations" and action in _INTEGRATION_METHOD_OPS:
        fixed = tool.fixed or {}
        if "integration" not in fixed or "path" not in fixed:
            return UNBOUND_INTEGRATION_TOOL, (
                f"'{tool.operation}' needs fixed.integration and fixed.path; "
                "an unbound call reaches every endpoint of every connected integration"
            )
    return None


def _output_problem(tool: ToolDeclaration) -> Optional[str]:
    """Why a tool's output is not a usable JSON Schema, or None."""
    if tool.output is None:
        return None
    from jsonschema import Draft7Validator
    from jsonschema.exceptions import SchemaError
    try:
        Draft7Validator.check_schema(tool.output)
    except SchemaError as exc:
        return f"output is not a valid JSON Schema: {exc.message}"
    return None


def tool_problems(
    tools: List[ToolDeclaration],
    models: Mapping[str, Any],
    modules: Iterable[str],
    file: str = "",
    path: str = "tools",
    other_names: Iterable[str] = (),
    context: str = "mcp",
) -> List[Problem]:
    """Every problem with the declared tools: operations that name no callable operation, and
    tool names used twice (also against other_names, e.g. Python function tools)."""
    problems = []
    modules = list(modules)
    taken = {name: "a function tool" for name in other_names}
    for tool in tools:
        where = f"{path}.{tool.name}"
        found = _ref_problem(tool, models, modules)
        if found:
            code, message = found
            if code == UNBOUND_INTEGRATION_TOOL and context == "agent":
                problems.append(warning(code, f"{tool.name}: {message}", file, where))
            else:
                problems.append(error(code, f"{tool.name}: {message}", file, where))
        output_problem = _output_problem(tool)
        if output_problem:
            problems.append(error(INVALID_TOOL_OUTPUT, f"{tool.name}: {output_problem}", file, f"{where}.output"))
        if tool.name in taken:
            problems.append(error(DUPLICATE_TOOL_NAME,
                                  f"{tool.name}: tool name '{tool.name}' is also used by {taken[tool.name]}",
                                  file, where))
        else:
            taken[tool.name] = f"'{tool.operation}'"
    return problems


def kind(tool: ToolDeclaration, models: Mapping[str, Any]) -> str:
    """MODEL, MODULE, or GRAPHQL, for a declaration that passed tool_problems()."""
    if tool.operation == GRAPHQL:
        return GRAPHQL
    return MODEL if tool.owner in models else MODULE


def needs_confirmation(tool: ToolDeclaration, models: Mapping[str, Any]) -> bool:
    """Whether a person approves the tool before it runs: its requires_confirmation, else true
    for an operation that writes or deletes. A graphql mutation must set it (tool_problems)."""
    if tool.requires_confirmation is not None:
        return tool.requires_confirmation
    if tool.operation == GRAPHQL:
        return False
    if tool.owner in models:
        from kirak.core.model_schemas import CRUD_EFFECTS
        return CRUD_EFFECTS.get(tool.action) in (WRITE, DESTRUCTIVE)
    spec = find_operation(tool.operation)
    return spec is not None and spec.effect in (WRITE, DESTRUCTIVE)


def tool_info(
    declaration: ToolDeclaration,
    models: Mapping[str, Any],
) -> Tuple[str, Dict[str, Any]]:
    """Return (description, input_schema) for a native tool declaration.

    Model operations derive their schema from the app's models (same source as
    MCP); module operations from the catalog spec. Falls back gracefully when
    models are not yet loaded (e.g. in tests).
    """
    # graphql kind
    if declaration.operation == GRAPHQL:
        desc = declaration.description or "Run a fixed GraphQL query with the given variables."
        p = declaration.params or {}
        schema = {"type": "object", "properties": dict(p)} if p else {"type": "object"}
        return desc, schema

    owner = declaration.owner

    if owner in models:
        from kirak.core.model_schemas import OPERATION_SUMMARIES, model_fields, operation_input_schema
        fields = model_fields(models[owner] or {})
        desc = declaration.description or (OPERATION_SUMMARIES[declaration.action].format(m=owner) + ".")
        return desc, operation_input_schema(fields, declaration.action)

    spec = find_operation(declaration.operation)
    if spec is not None:
        desc = declaration.description or spec.description
        fixed_keys = set(declaration.fixed or {})
        schema = params_schema(spec, exclude=fixed_keys)
        if declaration.params:
            props = dict(schema.get("properties") or {})
            for k, constraints in declaration.params.items():
                props[k] = {**props.get(k, {}), **constraints}
            schema = {**schema, "properties": props}
        return desc, schema

    # Operation is not a known module op and models are not loaded -- minimal fallback.
    return declaration.description or declaration.operation, declaration.params or {"type": "object"}

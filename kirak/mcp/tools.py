# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
A server's tools: their MCP definitions (name, description, input schema, annotations) and
running one for a caller.

A model operation's input schema comes from models.json (kirak.core.model_schemas), a module
operation's from kirak.catalog (with fixed keys excluded and params constraints applied), a
graphql tool's from its params; a Python tool's from its signature (kirak.mcp.functions).
An ai.run_agent tool that fixes "agent" takes that agent's description, input_schema fields
and output type. A tool's declared "output" becomes its outputSchema, and each result
is checked against it. Every call runs as the caller.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional

from jsonschema import Draft7Validator
from mcp import types
from pydantic import ValidationError

from kirak.catalog.assemble import find_operation, params_schema
from kirak.catalog.types import DESTRUCTIVE, READ, WRITE
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException
from kirak.core.model_schemas import CRUD_EFFECTS, FIELD_TYPES, OPERATION_SUMMARIES, model_fields, operation_input_schema
from kirak.core.operation_refs import run_operation
from kirak.core.context import reset_user_context, set_user_context
from kirak.core.tool_declarations import MODEL, ToolDeclaration, kind
from kirak.mcp.functions import FunctionTool, invoke

logger = logging.getLogger("mcp")

INVALID_ARGUMENTS = "INVALID_ARGUMENTS"
UNKNOWN_TOOL = "UNKNOWN_TOOL"
CONFIRMATION_UNAVAILABLE = "CONFIRMATION_UNAVAILABLE"
CONFIRMATION_DECLINED = "CONFIRMATION_DECLINED"
CONFIRMATION_USED = "CONFIRMATION_USED"
INTERNAL_ERROR = "INTERNAL_ERROR"
TOOL_TIMEOUT = "TOOL_TIMEOUT"
OUTPUT_SCHEMA_MISMATCH = "OUTPUT_SCHEMA_MISMATCH"

# HTTP-style status of the MCP-only error codes, for the error envelope (Kirak errors carry their own).
_ERROR_STATUS = {
    INVALID_ARGUMENTS: 400, UNKNOWN_TOOL: 404, CONFIRMATION_UNAVAILABLE: 400, CONFIRMATION_DECLINED: 403,
    CONFIRMATION_USED: 409,
    INTERNAL_ERROR: 500, TOOL_TIMEOUT: 504, OUTPUT_SCHEMA_MISMATCH: 502, "MISSING_TOKEN": 401,
}

_GRAPHQL_OP = "graphql"
RUN_AGENT_OP = "ai.run_agent"
_MISMATCHES_SHOWN = 3


@dataclass(frozen=True)
class ServerTool:
    """One tool of a server: a declared operation (ref) or a Python function."""

    definition: types.Tool
    requires_confirmation: bool = False
    timeout: Optional[float] = None
    ref: Optional[str] = None
    function: Optional[FunctionTool] = None
    fixed: Optional[Dict[str, Any]] = None
    # The declared output's data schema: each result is checked against it.
    output: Optional[Dict[str, Any]] = None


def _output(data: Dict[str, Any], paginated: bool = False) -> Dict[str, Any]:
    """The structured result of a Kirak operation: the REST success envelope around data."""
    properties: Dict[str, Any] = {
        "statusCode": {"type": "integer"},
        "status": {"type": "string"},
        "message": {"type": "string"},
        "data": data,
    }
    if paginated:
        properties["pagination"] = {"type": ["object", "null"], "description": "Page, limit and totals."}
    return {"type": "object", "properties": properties, "required": ["data"]}


def _record_field(field: Any) -> Dict[str, Any]:
    """JSON Schema of one field of a returned record. Every driver returns booleans as bool and
    the serializer turns decimals into numbers and dates into ISO strings, so the type is the
    same on every database. Any field but the key can be null. A json field stays untyped: it
    holds any JSON value."""
    schema = dict(FIELD_TYPES.get(field.type, {}))
    if "type" in schema and not field.primary_key:
        schema["type"] = [schema["type"], "null"]
    schema["description"] = f"{field.type} field"
    return schema


def _model_output(fields: List[Any], operation: str) -> Optional[Dict[str, Any]]:
    """Output schema of a model tool where the shape is fixed."""
    if operation in ("fetch", "search"):
        record = {"type": "object", "properties": {
            f.name: _record_field(f) for f in fields if not f.write_only
        }}
        return _output({"type": "array", "items": record}, paginated=True)
    if operation == "exists":
        return _output({"type": "object", "properties": {"exists": {"type": "boolean"}}})
    return None


def _inline_defs(schema: Dict[str, Any]) -> Dict[str, Any]:
    """A Pydantic model's JSON Schema with its "#/$defs/..." references resolved, so it can sit
    inside another schema."""
    definitions = schema.get("$defs") or {}

    def resolve(node: Any) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref", "")
            if ref.startswith("#/$defs/"):
                target = definitions[ref.rsplit("/", 1)[-1]]
                return resolve({**target, **{k: v for k, v in node.items() if k != "$ref"}})
            return {k: resolve(v) for k, v in node.items() if k != "$defs"}
        if isinstance(node, list):
            return [resolve(v) for v in node]
        return node

    return resolve(schema)


def _agent_tool(declaration: ToolDeclaration, agent: Any, description: str, schema: Dict[str, Any],
                result: Dict[str, Any]) -> tuple:
    """(description, input schema, output data schema) of an ai.run_agent tool whose agent is
    known: the agent's description, its input_schema fields beside the run's own, and its output
    type (its output_schema class, else text)."""
    own = agent.input_schema if isinstance(agent.input_schema, dict) else {}
    props = dict(schema.get("properties") or {})
    for key, value in (own.get("properties") or {}).items():
        props.setdefault(key, value)
    required = list(schema.get("required") or [])
    required += [key for key in own.get("required") or [] if key not in required]
    schema = {**schema, "properties": props}
    if required:
        schema["required"] = required
    if agent.output_schema is not None and hasattr(agent.output_schema, "model_json_schema"):
        output = _inline_defs(agent.output_schema.model_json_schema())
    else:
        output = {"type": "string", "description": "The agent's answer."}
    data = {**result, "properties": {**result.get("properties", {}), "output": output}}
    return declaration.description or agent.description or description, schema, data


def _describe(declaration: ToolDeclaration, models: Mapping[str, Any],
              agents: Optional[Mapping[str, Any]] = None) -> tuple:
    """(description, input schema, output schema or None, effect) of a declared tool."""
    if declaration.operation == _GRAPHQL_OP:
        from graphql import parse as _gql_parse, OperationType
        from graphql.language.ast import OperationDefinitionNode
        effect = READ
        try:
            ast = _gql_parse((declaration.fixed or {}).get("query", ""))
            for d in ast.definitions:
                if isinstance(d, OperationDefinitionNode) and d.operation == OperationType.MUTATION:
                    effect = WRITE
                    break
        except Exception:
            pass
        desc = declaration.description or "Run a fixed GraphQL query with the given variables."
        p = declaration.params or {}
        schema = {"type": "object", "properties": dict(p)} if p else {"type": "object"}
        output = _output(declaration.output) if declaration.output is not None else None
        return desc, schema, output, effect

    if kind(declaration, models) == MODEL:
        owner, action = declaration.owner, declaration.action
        fields = model_fields(models[owner] or {})
        output = _output(declaration.output) if declaration.output is not None else _model_output(fields, action)
        return (OPERATION_SUMMARIES[action].format(m=owner) + ".",
                operation_input_schema(fields, action),
                output,
                CRUD_EFFECTS[action])

    spec = find_operation(declaration.operation)
    fixed_keys = set(declaration.fixed or {})
    schema = params_schema(spec, exclude=fixed_keys)
    if declaration.params:
        props = dict(schema.get("properties") or {})
        for k, constraints in declaration.params.items():
            props[k] = {**props.get(k, {}), **constraints}
        schema = {**schema, "properties": props}
    description, data = spec.description, spec.result
    agent = (agents or {}).get((declaration.fixed or {}).get("agent"))
    if declaration.operation == RUN_AGENT_OP and agent is not None:
        description, schema, data = _agent_tool(declaration, agent, description, schema, spec.result)
    if declaration.output is not None:
        data = declaration.output
    output = _output(data) if data else None
    return description, schema, output, spec.effect


def _annotations(read_only: bool, destructive: bool) -> types.ToolAnnotations:
    return types.ToolAnnotations(read_only_hint=read_only, destructive_hint=destructive, open_world_hint=False)


def build_tools(declarations: List[ToolDeclaration], functions: List[FunctionTool],
                models: Mapping[str, Any], agents: Optional[Mapping[str, Any]] = None) -> Dict[str, ServerTool]:
    """The server's tools by name: the declared operations, then the Python tools. Both must
    have passed tool_problems() (which also rules out a name used twice). agents: the app's
    agent definitions by name, for ai.run_agent tools."""
    tools = {}
    for declaration in declarations:
        description, schema, output, effect = _describe(declaration, models, agents)
        if declaration.requires_confirmation is None:
            requires_conf = effect in (WRITE, DESTRUCTIVE)
        else:
            requires_conf = declaration.requires_confirmation
        tools[declaration.name] = ServerTool(
            definition=types.Tool(
                name=declaration.name,
                description=declaration.description or description,
                input_schema=schema,
                output_schema=output,
                annotations=_annotations(effect == READ, effect == DESTRUCTIVE),
            ),
            requires_confirmation=requires_conf,
            timeout=declaration.timeout,
            ref=declaration.operation,
            fixed=declaration.fixed,
            output=declaration.output,
        )
    for function in functions:
        tools[function.name] = ServerTool(
            definition=types.Tool(
                name=function.name,
                description=function.description,
                input_schema=function.input_schema,
                annotations=_annotations(function.read_only, function.destructive),
            ),
            requires_confirmation=function.requires_confirmation,
            timeout=function.timeout,
            function=function,
        )
    return tools


def error_result(code: str, message: str, status_code: Optional[int] = None,
                 details: Optional[Dict[str, Any]] = None) -> types.CallToolResult:
    """A tool error in the REST error envelope: statusCode, status, error, message, data."""
    payload: Dict[str, Any] = {
        "statusCode": status_code or _ERROR_STATUS.get(code, 400),
        "status": "error",
        "error": code,
        "message": message,
        "data": None,
    }
    if details:
        payload["details"] = details
    payload = json.loads(json.dumps(payload, default=str))
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(payload))],
        structured_content=payload,
        is_error=True,
    )


def _success_result(envelope: Any) -> types.CallToolResult:
    """A Kirak operation's result exactly as the REST API answers it (the success envelope)."""
    structured = envelope if isinstance(envelope, dict) else create_success_response(envelope)
    structured = json.loads(json.dumps(structured, default=str))
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(structured))],
        structured_content=structured,
    )


def _unknown_keys(schema: Mapping[str, Any], instance: Mapping[str, Any]) -> List[str]:
    patterns = [re.compile(p) for p in schema.get("patternProperties") or {}]
    known = schema.get("properties") or {}
    return [k for k in instance if k not in known and not any(p.match(k) for p in patterns)]


def argument_errors(tool: ServerTool, arguments: Mapping[str, Any]) -> List[str]:
    validator = Draft7Validator(tool.definition.input_schema)
    problems = []
    for e in validator.iter_errors(dict(arguments)):
        where = ".".join(map(str, e.absolute_path)) or "arguments"
        if e.validator == "additionalProperties" and isinstance(e.instance, dict):
            # jsonschema's own message quotes the filter-operator regex; name the keys instead
            unknown = ", ".join(f"'{k}'" for k in _unknown_keys(e.schema, e.instance))
            problems.append(f"{where}: unknown argument(s) {unknown}")
        else:
            problems.append(f"{where}: {e.message}")
    return problems


def _output_mismatch(tool: ServerTool, envelope: Any) -> Optional[str]:
    """Where a result breaks the tool's declared output, and how (the first few); None when it matches."""
    if tool.output is None or not isinstance(envelope, dict):
        return None
    problems = [
        f"{'.'.join(['data', *map(str, e.absolute_path)])}: {e.message}"
        for e in Draft7Validator(tool.output).iter_errors(envelope.get("data"))
    ]
    if not problems:
        return None
    shown = "; ".join(problems[:_MISMATCHES_SHOWN])
    return shown + (f"; and {len(problems) - _MISMATCHES_SHOWN} more" if len(problems) > _MISMATCHES_SHOWN else "")


def envelope_result(tool: ServerTool, envelope: Any) -> types.CallToolResult:
    """A Kirak operation's envelope as the tool's result: an error envelope as a tool error, a
    success checked against the tool's declared output."""
    if isinstance(envelope, dict) and envelope.get("status") == "error":
        return error_result(str(envelope.get("error") or INTERNAL_ERROR),
                            str(envelope.get("message") or ""),
                            envelope.get("statusCode"), envelope.get("details"))
    mismatch = _output_mismatch(tool, envelope)
    if mismatch is not None:
        name = tool.definition.name
        logger.warning("MCP tool '%s': the result does not match its declared output (%s)", name, mismatch)
        return error_result(OUTPUT_SCHEMA_MISMATCH,
                            f"'{name}' returned a result that does not match its declared output ({mismatch}). "
                            f"Fix the tool's output in its MCP server file.")
    return _success_result(envelope)


def _function_result(value: Any) -> types.CallToolResult:
    """A Python tool's return value: a dict as it is, anything else under "result"."""
    structured = value if isinstance(value, dict) else {"result": value}
    structured = json.loads(json.dumps(structured, default=str))
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(structured))],
        structured_content=structured,
    )


async def _run(kirak: Any, tool: ServerTool, arguments: Dict[str, Any], caller: Any,
               client_ip: Optional[str]) -> types.CallToolResult:
    if tool.ref is not None:
        call_params = dict(arguments)
        if tool.fixed:
            if tool.ref == _GRAPHQL_OP:
                call_params = {"query": tool.fixed["query"], "variables": call_params}
            else:
                call_params.update(tool.fixed)
        envelope = await run_operation(kirak, tool.ref, call_params, caller, client_ip)
        return envelope_result(tool, envelope)
    token = set_user_context(caller)
    try:
        return _function_result(await invoke(tool.function, arguments))
    finally:
        reset_user_context(token)


async def call_tool(kirak: Any, tool: ServerTool, arguments: Mapping[str, Any], caller: Any,
                    client_ip: Optional[str] = None) -> types.CallToolResult:
    """Run one tool as the caller, after checking its arguments. Kirak errors come back as
    tool errors (is_error), so the calling model can read and react to them. Confirmation is
    the server's job (server.py), before this is called."""
    problems = argument_errors(tool, arguments)
    if problems:
        return error_result(INVALID_ARGUMENTS, "; ".join(problems))
    name = tool.definition.name
    try:
        return await asyncio.wait_for(_run(kirak, tool, dict(arguments), caller, client_ip), tool.timeout)
    except asyncio.TimeoutError:
        return error_result(TOOL_TIMEOUT, f"'{name}' did not finish within {tool.timeout:g} seconds")
    except KirakException as e:
        return error_result(e.code or INTERNAL_ERROR, e.message, e.status_code, e.details)
    except ValidationError as e:
        return error_result(INVALID_ARGUMENTS, str(e))
    except Exception:
        logger.exception("MCP tool '%s' failed", name)
        return error_result(INTERNAL_ERROR, "The tool failed; see the server log")

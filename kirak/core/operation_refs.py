# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Runs an operation named by a ref, for anything that offers Kirak operations as tools
(AI agents, MCP servers):

    "<model>.<operation>"   a CRUD operation on one of the app's models   orders.fetch
    "<module>.<operation>"  a module operation declared in kirak.catalog  payments.refund_payment

Only CRUD operations and declared module operations can be named: a ref never reaches
another method of a module. The call runs as the given caller, so access rules, row-level
security and hooks apply as for REST.

Internal to Kirak: not part of the public API (docs/reference/api-stability.md),
so it may change in any release.
"""
from __future__ import annotations

from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

from kirak.catalog.assemble import find_operation
from kirak.catalog.specs.core import CRUD_OPERATIONS
from kirak.core.context import reset_user_context, set_user_context
from kirak.core.exceptions import ValidationError
from kirak.core.utils.crud_rate_limit import check_tool_rate_limit
from kirak.core.utils.route_parameters import OR_REFUSAL, crud_params

Call = Callable[[Dict[str, Any]], Awaitable[Any]]


class OperationRefError(ValueError):
    """A ref that names no operation Kirak can run."""


def split_ref(ref: str) -> Tuple[str, str]:
    """(owner, operation) of "<owner>.<operation>"."""
    owner, dot, operation = ref.partition(".")
    if not dot or not owner or not operation:
        raise OperationRefError(f"Invalid operation ref '{ref}': expected '<model>.<operation>' or '<module>.<operation>'")
    return owner, operation


def resolve(kirak: Any, ref: str) -> Call:
    """The coroutine function that runs the ref with a params dict. Raises OperationRefError."""
    if ref == "graphql":
        return lambda params: kirak.graphql(params)
    owner, operation = split_ref(ref)
    models = getattr(kirak, "models", None) or {}
    if owner in models:
        if operation not in CRUD_OPERATIONS:
            raise OperationRefError(f"'{ref}': model '{owner}' has no operation '{operation}'")
        method = getattr(kirak, operation)
        return lambda params: method(owner, **_crud_arguments(operation, params))
    if find_operation(ref) is None:
        raise OperationRefError(f"'{ref}': '{owner}' is not a model, or not a module with operation '{operation}'")
    module = getattr(kirak, owner, None)
    if module is None:
        raise OperationRefError(f"'{ref}': module '{owner}' is not available")
    method = getattr(module, operation)
    return lambda params: method(params)


def _crud_arguments(operation: str, params: Dict[str, Any]) -> Dict[str, Any]:
    """A tool's {"where", "data", <options>} as the facade's keyword arguments. Checked first,
    so a key the operation does not take is a 400, not a TypeError."""
    arguments = {k: v for k, v in crud_params(operation, params).items() if not k.startswith("_")}
    if "or_groups" in arguments:
        raise ValidationError(OR_REFUSAL)
    if operation == "search":
        arguments["term"] = arguments.pop("search", None)
    return arguments


async def run_operation(kirak: Any, ref: str, params: Optional[Dict[str, Any]], current_user: Any,
                        client_ip: Optional[str] = None) -> Any:
    """Run the ref as current_user and return the operation's result envelope. A model
    operation first counts against the model's rate_limit, as on REST (429 envelope when
    over it); client_ip is the caller's, when the call came over HTTP."""
    call = resolve(kirak, ref)
    if ref != "graphql":
        owner, operation = split_ref(ref)
        if owner in (getattr(kirak, "models", None) or {}):
            refused = await check_tool_rate_limit(kirak, owner, operation, current_user, client_ip)
            if refused is not None:
                return refused
    token = set_user_context(current_user)
    try:
        return await call(params or {})
    finally:
        reset_user_context(token)

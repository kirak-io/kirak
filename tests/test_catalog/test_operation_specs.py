# SPDX-License-Identifier: Apache-2.0
"""Module operation specs: well-formed, and every params key the code reads is declared.

The drift guards read the source: a key an operation (or, for payments, a provider) reads
from its params dict must be a ParamSpec of that operation, so a new key cannot ship
undocumented. Keys the framework itself passes (the request, the caller, rows) are listed
in the *_INTERNAL sets below.
"""
import ast
import inspect
from pathlib import Path

import pytest

from kirak.catalog import assemble, specs
from kirak.catalog.types import ARRAY, EFFECTS, OBJECT

PACKAGE_DIR = Path(__file__).resolve().parents[2] / "kirak"
JSON_TYPES = {"string", "integer", "number", "boolean", ARRAY, OBJECT}
PARAM_NAMES = {"params", "payload"}

ALL_OPERATIONS = [
    pytest.param(module, op, id=f"{module.name}.{op.name}")
    for module in specs.MODULES
    for op in module.operations
]

# Keys the framework passes that are not caller parameters.
WRAPPER_INTERNAL = {
    "request", "_kirak_caller", "background_tasks", "deps", "message", "extra_context",
    "_deferred_tool_results", "_deferred_message_history", "_bearer_token", "_client_ip",
}
# Keys a payments wrapper adds before calling the provider.
PROVIDER_INTERNAL = {"method", "initiated_by"}
# Provider method -> the operation that calls it, where the names differ.
PROVIDER_METHOD_OPERATIONS = {
    "start_payment_method_setup": "setup_payment_method",
    "create_merchant_account": "onboard_merchant",
    "get_account_status": "get_merchant_status",
    "handle_webhook": "webhook",
}


def _provider_types(module):
    return {spec.type for kind in module.provider_kinds for spec in kind.providers}


@pytest.mark.parametrize("module, op", ALL_OPERATIONS)
def test_operation_is_well_formed(module, op):
    assert op.description, op.name
    assert op.effect in EFFECTS
    assert not (op.capability and op.providers), "capability or providers, not both"
    names = [p.name for p in op.params]
    assert len(names) == len(set(names)), f"duplicate params: {names}"
    types = _provider_types(module)
    assert set(op.providers) <= types
    if op.capability:
        assert assemble.operation_providers(module, op), f"no provider has {op.capability}"
    supported = set(assemble.operation_providers(module, op) or types)
    for param in op.params:
        assert param.type in JSON_TYPES, param.name
        assert param.description, param.name
        assert (param.items is not None) == (param.type == ARRAY), param.name
        assert set(param.providers) <= supported, f"{param.name}: {set(param.providers) - supported}"
        if param.enum and param.default is not None:
            assert param.default in param.enum, param.name


@pytest.mark.parametrize("module, op", ALL_OPERATIONS)
def test_params_schema_is_json_schema(module, op):
    schema = assemble.params_schema(op)
    assert schema["type"] == "object"
    assert set(schema["properties"]) == {p.name for p in op.params}
    assert schema.get("required", []) == [p.name for p in op.params if p.required]


def _keys_read(func: ast.AST) -> set:
    """Keys read from a params/payload dict: .get("k"), ["k"], "k" in params."""
    keys = set()
    for node in ast.walk(func):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            owner = node.func.value
            if (isinstance(owner, ast.Name) and owner.id in PARAM_NAMES and node.func.attr == "get"
                    and node.args and isinstance(node.args[0], ast.Constant)):
                keys.add(node.args[0].value)
        if (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name)
                and node.value.id in PARAM_NAMES and isinstance(node.slice, ast.Constant)):
            keys.add(node.slice.value)
        if (isinstance(node, ast.Compare) and isinstance(node.left, ast.Constant)
                and isinstance(node.ops[0], (ast.In, ast.NotIn))
                and isinstance(node.comparators[0], ast.Name) and node.comparators[0].id in PARAM_NAMES):
            keys.add(node.left.value)
    return {k for k in keys if isinstance(k, str)}


def _operation_functions(module_name):
    """_<operation> functions defined in kirak/<module>/operations/*.py (and ai.py for ai)."""
    files = list((PACKAGE_DIR / module_name / "operations").glob("*.py"))
    if module_name == "ai":
        files.append(PACKAGE_DIR / "ai" / "ai.py")
    functions = {}
    for path in files:
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("_"):
                functions[node.name[1:]] = node
    return functions


@pytest.mark.parametrize("module", [m for m in specs.MODULES if m.operations], ids=lambda m: m.name)
def test_every_key_an_operation_reads_is_declared(module):
    functions = _operation_functions(module.name)
    undeclared = {}
    for op in module.operations:
        func = functions.get(op.name)
        if func is None:
            continue
        missing = _keys_read(func) - {p.name for p in op.params} - WRAPPER_INTERNAL
        if missing:
            undeclared[op.name] = sorted(missing)
    assert not undeclared, f"params read but not in the spec: {undeclared}"


def _provider_classes():
    from kirak.catalog.specs import payments
    for spec in payments.PROVIDERS.values():
        module_path, _, class_name = spec.class_path.partition(":")
        yield spec.type, getattr(__import__(module_path, fromlist=[class_name]), class_name)


def _method_keys(cls, name, seen=None):
    """Keys a provider method reads, following self.<helper>(..., params) calls."""
    seen = seen if seen is not None else set()
    if name in seen or not hasattr(cls, name):
        return set()
    seen.add(name)
    try:
        source = inspect.getsource(getattr(cls, name))
    except (OSError, TypeError):
        return set()
    func = ast.parse(inspect.cleandoc("\n" + source)) if source.startswith((" ", "\t")) else ast.parse(source)
    keys = _keys_read(func)
    for node in ast.walk(func):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "self"
                and any(isinstance(a, ast.Name) and a.id in PARAM_NAMES for a in node.args)):
            keys |= _method_keys(cls, node.func.attr, seen)
    return keys


def test_every_key_a_payments_provider_reads_is_declared():
    from kirak.catalog.specs import payments
    ops = {op.name: op for op in payments.OPERATIONS}
    undeclared = {}
    for provider_type, cls in _provider_classes():
        for method in list(ops) + list(PROVIDER_METHOD_OPERATIONS):
            op = ops.get(PROVIDER_METHOD_OPERATIONS.get(method, method))
            if op is None or method in ("connect_checkout",):
                continue
            declared = {p.name for p in op.params
                        if not p.providers or provider_type in p.providers}
            missing = _method_keys(cls, method) - declared - PROVIDER_INTERNAL
            if missing:
                undeclared[f"{provider_type}.{method}"] = sorted(missing)
    assert not undeclared, f"provider params not declared for that provider: {undeclared}"


def test_module_detail_lists_operation_objects():
    detail = assemble.module_detail(specs.MODULES_BY_NAME["payments"], None)
    refund = next(op for op in detail["operations"] if op["name"] == "refund_payment")
    assert refund["effect"] == "destructive"
    assert refund["params"]["required"] == ["payment_id"]
    assert refund["params"]["properties"]["reason"]["x-kirak-providers"] == ["airwallex", "paddle", "square", "xendit"]
    cancel = next(op for op in detail["operations"] if op["name"] == "cancel_subscription")
    assert "stripe" in cancel["providers"] and "telr" not in cancel["providers"]
    webhook = next(op for op in detail["operations"] if op["name"] == "webhook")
    assert webhook["tool_safe"] is False


# Params that carry a credential: an operation taking one cannot be an MCP or agent tool, or
# the secret would pass through the model's context.
CREDENTIAL_PARAMS = {
    "password", "current_password", "new_password", "confirm_password", "token", "refreshToken",
    "otp", "code", "mfa_code", "id_token", "access_token", "code_verifier",
}
# Operations whose result carries a credential: an API key, a TOTP secret and backup codes,
# a link with a reset token.
CREDENTIAL_RESULTS = {"auth.create_api_key", "auth.setup_mfa", "auth.generate_verification_link"}


@pytest.mark.parametrize("module, op", [p for p in ALL_OPERATIONS
                                        if {s.name for s in p.values[1].params} & CREDENTIAL_PARAMS
                                        or p.id in CREDENTIAL_RESULTS])
def test_operations_handling_credentials_are_not_tool_safe(module, op):
    assert op.tool_safe is False


def test_hook_events_still_come_from_operation_names():
    detail = assemble.module_detail(specs.MODULES_BY_NAME["notifications"], None)
    names = {event["name"] for event in detail["hook_events"]}
    assert {"before_send_email", "after_send_email"} <= names


@pytest.mark.parametrize("module, op", [p for p in ALL_OPERATIONS if p.values[1].result], ids=lambda x: getattr(x, "name", ""))
def test_declared_results_are_json_schema_objects(module, op):
    """An object, or an array for an operation that answers with a list (as a model fetch does)."""
    from jsonschema import Draft7Validator

    Draft7Validator.check_schema(op.result)
    assert op.result["type"] in ("object", "array")


def test_every_vector_operation_declares_its_result():
    """delete too, since every store reports {"deleted": N | null}."""
    from kirak.catalog.specs import vector

    assert [op.name for op in vector.OPERATIONS if not op.result] == []


def test_logout_token_is_described_as_the_refresh_token():
    # Logout looks the token up in auth_tokens, which holds refresh tokens; an agent
    # that sent the access token, as the spec said, got 404 "Token not found".
    logout = next(op for op in specs.MODULES_BY_NAME["auth"].operations if op.name == "logout")
    token = next(p for p in logout.params if p.name == "token")
    assert "refresh token" in token.description
    assert "access token" not in token.description


def test_payment_method_result_lists_the_public_fields():
    from kirak.catalog.specs import payments
    from kirak.payments.operations.payment_methods import PUBLIC_METHOD_FIELDS

    assert payments._PUBLIC_METHOD_FIELDS == PUBLIC_METHOD_FIELDS

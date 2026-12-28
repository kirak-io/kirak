"""Checks a module's real answers against its operations' declared results (OperationSpec.result).

openapi.json publishes result as the route's 200 answer and MCP checks tool results against it, so a
module's test suite checks every successful answer it produces: a field the code sends that the schema
types differently, or a required field it leaves out, fails the test that produced it. A test module
whose spies or stubs answer with stand-in data marks itself stub_answers.

A module's conftest calls wrap_operations() at import and defines the autouse fixture with
answers_match_their_results(). The operation functions are wrapped where they are defined: a conftest
is imported before its test modules, so their `from kirak.<module>.operations... import _<operation>`
gets the wrapped function, and so does the module class, which reads them when it is made.
"""

import functools
import importlib
import json
import pkgutil
from typing import Any, Dict, Iterable, List, Optional

from jsonschema import Draft7Validator

_mismatches: List[str] = []
_checking = [False]


def _checked(name: str, function: Any, validator: Draft7Validator) -> Any:
    @functools.wraps(function)
    async def run(*args, **kwargs):
        result = await function(*args, **kwargs)
        if _checking[0] and isinstance(result, dict) and result.get("status") == "success" and "data" in result:
            for error in validator.iter_errors(result["data"]):
                _mismatches.append(f"{name}: {error.json_path}: {error.message}")
        return result
    return run


def wrap_operations(module: str, operations: Iterable[Any], package: Optional[str] = None) -> None:
    """Wrap `_<operation>` in `module` (the module class's file) and in `package` (its operations package,
    when it has one) for each operation with a declared result."""
    modules = [importlib.import_module(module)]
    if package is not None:
        operations_package = importlib.import_module(package)
        modules += [importlib.import_module(f"{package}.{info.name}")
                    for info in pkgutil.iter_modules(operations_package.__path__)]
    wrapped = {}
    for operation in operations:
        if operation.result is None:
            continue
        attribute = "_" + operation.name
        validator = Draft7Validator(operation.result)
        for target in modules:
            function = getattr(target, attribute, None)
            if function is None:
                continue
            if function not in wrapped:
                wrapped[function] = _checked(operation.name, function, validator)
            setattr(target, attribute, wrapped[function])


def wrap_methods(package: str, operations: Iterable[Any], methods: Dict[str, str]) -> None:
    """Wrap the methods named in `methods` (method name -> operation name) on each class defined
    in `package`'s modules: for an operation that returns a provider method's answer unchanged,
    whose tests call the provider directly."""
    results = {operation.name: operation.result for operation in operations if operation.result is not None}
    package_module = importlib.import_module(package)
    for info in pkgutil.iter_modules(package_module.__path__):
        module = importlib.import_module(f"{package}.{info.name}")
        for cls in vars(module).values():
            if not isinstance(cls, type) or cls.__module__ != module.__name__:
                continue
            for method, operation in methods.items():
                function = cls.__dict__.get(method)
                if function is not None and operation in results:
                    setattr(cls, method, _checked(operation, function, Draft7Validator(results[operation])))


def _checked_raw(name: str, function: Any, validator: Draft7Validator) -> Any:
    """A provider method that returns the data itself, not the envelope (a "success" flag is dropped)."""
    @functools.wraps(function)
    async def run(*args, **kwargs):
        result = await function(*args, **kwargs)
        if _checking[0] and isinstance(result, dict) and result.get("success", True) is not False:
            data = {key: value for key, value in result.items() if key != "success"}
            for error in validator.iter_errors(data):
                _mismatches.append(f"{name}: {error.json_path}: {error.message}")
        return result
    return run


def wrap_provider_answers(package: str, operations: Iterable[Any], bases: Dict[Any, str], method: str) -> None:
    """Wrap `method` on each class in `package`'s modules that subclasses one of `bases` (base class ->
    operation name), for an operation that answers with that method's dict as its data."""
    results = {operation.name: operation.result for operation in operations if operation.result is not None}
    package_module = importlib.import_module(package)
    for info in pkgutil.iter_modules(package_module.__path__):
        module = importlib.import_module(f"{package}.{info.name}")
        for cls in vars(module).values():
            if not isinstance(cls, type) or cls.__module__ != module.__name__ or method not in cls.__dict__:
                continue
            operation = next((name for base, name in bases.items() if issubclass(cls, base)), None)
            if operation in results:
                setattr(cls, method, _checked_raw(operation, cls.__dict__[method], Draft7Validator(results[operation])))


def _declared_answer(route: Any) -> Optional[Dict[str, Any]]:
    """The 200 answer schema a route declares with route_answer(), or None."""
    responses = (route.openapi_extra or {}).get("responses") or {}
    content = (responses.get("200") or {}).get("content") or {}
    return (content.get("application/json") or {}).get("schema")


def wrap_route_answers() -> None:
    """Check each JSON 200 answer of a route that declares its answer (route_answer) against it.
    Patches APIRoute.get_route_handler, which a route calls when it is made, so it applies to
    the apps the tests build after the conftest is imported."""
    from fastapi.routing import APIRoute

    if getattr(APIRoute.get_route_handler, "_checks_answers", False):
        return
    original = APIRoute.get_route_handler

    def get_route_handler(route):
        handler = original(route)
        schema = _declared_answer(route)
        if schema is None:
            return handler
        validator = Draft7Validator(schema)
        name = f"{','.join(sorted(route.methods))} {route.path}"

        async def run(request):
            response = await handler(request)
            body = getattr(response, "body", None)
            if _checking[0] and response.status_code == 200 and body and "json" in (response.media_type or ""):
                for error in validator.iter_errors(json.loads(body)):
                    _mismatches.append(f"{name}: {error.json_path}: {error.message}")
            return response
        return run

    get_route_handler._checks_answers = True
    APIRoute.get_route_handler = get_route_handler


def answers_match_their_results(request: Any):
    """The body of a module conftest's autouse fixture: check the answers of the test it wraps."""
    _mismatches.clear()
    _checking[0] = request.node.get_closest_marker("stub_answers") is None
    yield
    _checking[0] = False
    assert not _mismatches, "Answers that do not match the declared result:\n" + "\n".join(_mismatches)

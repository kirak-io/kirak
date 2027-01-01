# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
The project's own HTTP routes, found by reading its Python files. Internal.

    code_routes(root) -> {"routes": [...], "not_found": [...]}

Like `kirak validate --code` (kirak.validation.code), the files are parsed with `ast` and
never imported or run, so a tool can describe a project it must not execute. What a static
read can follow:

    app = FastAPI() / create_kirak_app()       kirak.app (any <x>.app)
    router = APIRouter(prefix="/p")            in a module or in a function
    @app.get("/x"), @router.post(...)          .api_route(..., methods=[...])
    app.add_api_route("/x", fn, methods=[...])
    app.include_router(router, prefix="/q")    a router into another router, and a router
                                               included from another file by its name

A path written with module-level string constants is resolved (f"/{MODEL}/items" with
MODEL = "orders"). A route declared once per item of a list written out in the file
(for t in TRANSITIONS: ... f"/{t['action']}") is listed once per item. Any other part only
known at run time becomes a path parameter named after it ({action} for t["action"]) and the
route is marked templated. A route left out of openapi.json (include_in_schema=False on it or on
its APIRouter) is marked hidden.
A route whose router is never included is not served, so it is listed in not_found with the
reason, as is a route whose path is not a string at all.
"""
from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from kirak.validation.code import APP_FACTORIES, ROUTE_METHODS, ROUTER_FACTORIES, _python_files

ALL_METHODS = "api_route"
ADD_ROUTE = "add_api_route"
INCLUDE = "include_router"
# Handler arguments FastAPI fills from the request itself, never from the query string.
_INJECTED = {"Request", "Response", "WebSocket", "BackgroundTasks", "HTTPConnection", "Caller", "SecurityScopes"}
_QUERY_TYPES = {"str", "int", "float", "bool", "UUID", "date", "datetime", "Optional", "List", "list"}
_JSON_DEFAULTS = {"Body"}
_FORM_DEFAULTS = {"Form", "File"}
_FORM_TYPES = {"UploadFile"}
_JSON_TYPES = {"dict", "Dict"}
_NOT_QUERY_DEFAULTS = {"Depends", "Security", "Header", "Cookie", "Path"} | _JSON_DEFAULTS | _FORM_DEFAULTS


def _name(node: Optional[ast.AST]) -> Optional[str]:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript):
        return _name(node.value)
    return None


def _hidden(call: ast.Call) -> bool:
    """Whether a route or an APIRouter is declared with include_in_schema=False."""
    return any(kw.arg == "include_in_schema" and isinstance(kw.value, ast.Constant) and kw.value.value is False
               for kw in call.keywords)


def _placeholder(node: ast.AST) -> str:
    """A path parameter name for a part only known at run time: t["action"] -> action."""
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
        return node.slice.value
    if isinstance(node, (ast.Name, ast.Attribute)):
        return _name(node) or "value"
    return "value"


class _Scope:
    """A module or a function: its routers and the string constants it binds."""

    def __init__(self, parent: Optional["_Scope"]) -> None:
        self.parent = parent
        self.routers: Dict[str, "_Router"] = {}
        self.strings: Dict[str, str] = {}

    def router(self, name: str) -> Optional["_Router"]:
        scope: Optional[_Scope] = self
        while scope is not None:
            if name in scope.routers:
                return scope.routers[name]
            scope = scope.parent
        return None

    def string(self, name: str) -> Optional[str]:
        scope: Optional[_Scope] = self
        while scope is not None:
            if name in scope.strings:
                return scope.strings[name]
            scope = scope.parent
        return None


class _Router:
    def __init__(self, name: str, prefix: str, file: str, line: int, top_level: bool, hidden: bool) -> None:
        self.name = name
        self.prefix = prefix
        self.file = file
        self.line = line
        self.top_level = top_level
        self.hidden = hidden
        self.routes: List[Dict[str, Any]] = []
        # Where it is included: (the router it is included into, or None for the app; the include's prefix)
        self.included: List[Tuple[Optional["_Router"], str]] = []


class _FileReader(ast.NodeVisitor):
    def __init__(self, relative: str) -> None:
        self.relative = relative
        self.scope = _Scope(None)
        self.apps: Set[str] = set()
        self.app_routes: List[Dict[str, Any]] = []
        self.routers: List[_Router] = []
        self.loose_includes: List[Tuple[str, str]] = []   # (router name, prefix) included into the app, not found here
        self.not_found: List[Dict[str, Any]] = []
        self._depth = 0
        self._loops: Dict[str, List[Dict[str, Any]]] = {}

    # -- scopes and names --

    def visit_Module(self, node: ast.Module) -> None:
        self._bind(node.body)
        self._loops = _loop_items(node)
        self.generic_visit(node)

    def _function(self, node: Any) -> None:
        for decorator in node.decorator_list:
            self._decorator(decorator, node)
        outer = self.scope
        self.scope = _Scope(outer)
        self._depth += 1
        self._bind(node.body)
        for statement in node.body:
            self.visit(statement)
        self._depth -= 1
        self.scope = outer

    visit_FunctionDef = _function
    visit_AsyncFunctionDef = _function

    def _bind(self, body: List[ast.stmt]) -> None:
        """String constants and routers a block binds, before its statements are read: a route
        may be declared above the line that names its prefix."""
        for statement in body:
            if not isinstance(statement, ast.Assign) or len(statement.targets) != 1:
                continue
            target = statement.targets[0]
            if not isinstance(target, ast.Name):
                continue
            value = statement.value
            text = self._text(value)
            if text is not None and not text[1]:
                self.scope.strings[target.id] = text[0]
            if not isinstance(value, ast.Call):
                continue
            factory = _name(value.func)
            if factory in APP_FACTORIES:
                self.apps.add(target.id)
            elif factory in ROUTER_FACTORIES:
                prefix = self._keyword_text(value, "prefix")
                router = _Router(target.id, prefix, self.relative, statement.lineno, self._depth == 0, _hidden(value))
                self.scope.routers[target.id] = router
                self.routers.append(router)

    def _text(self, node: Optional[ast.AST]) -> Optional[Tuple[str, bool]]:
        """(the string, whether a part was only known at run time), or None when it is not a string."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value, False
        if isinstance(node, ast.Name):
            known = self.scope.string(node.id)
            return (known, False) if known is not None else None
        if isinstance(node, ast.JoinedStr):
            parts, templated = [], False
            for value in node.values:
                if isinstance(value, ast.Constant):
                    parts.append(str(value.value))
                    continue
                inner = self._text(value.value) if isinstance(value, ast.FormattedValue) else None
                if inner is not None and value.format_spec is None:
                    parts.append(inner[0])
                    templated = templated or inner[1]
                else:
                    parts.append("{" + _placeholder(value.value) + "}")
                    templated = True
            return "".join(parts), templated
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = self._text(node.left), self._text(node.right)
            if left is not None and right is not None:
                return left[0] + right[0], left[1] or right[1]
        return None

    def _keyword_text(self, call: ast.Call, keyword: str) -> str:
        for kw in call.keywords:
            if kw.arg == keyword:
                text = self._text(kw.value)
                return text[0] if text is not None else ""
        return ""

    # -- receivers --

    def _receiver(self, func: ast.AST) -> Tuple[str, Optional[_Router]]:
        """("app", None), ("router", router) or ("", None) for a call's receiver."""
        if not isinstance(func, ast.Attribute):
            return "", None
        owner = func.value
        if isinstance(owner, ast.Name):
            if owner.id in self.apps:
                return "app", None
            router = self.scope.router(owner.id)
            if router is not None:
                return "router", router
        if isinstance(owner, ast.Attribute) and owner.attr == "app":
            return "app", None   # kirak.app, self.app
        return "", None

    # -- routes --

    def _decorator(self, decorator: ast.AST, handler: Any) -> None:
        if not (isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute)):
            return
        attr = decorator.func.attr
        if attr == ALL_METHODS:
            methods = self._methods(decorator) or ["GET"]
        elif attr in ROUTE_METHODS:
            methods = [ROUTE_METHODS[attr]]
        else:
            return
        self._route(decorator, methods, handler)

    def visit_Call(self, node: ast.Call) -> None:
        attr = node.func.attr if isinstance(node.func, ast.Attribute) else None
        if attr == ADD_ROUTE:
            self._route(node, self._methods(node) or ["GET"], None)
        elif attr == INCLUDE:
            self._include(node)
        self.generic_visit(node)

    @staticmethod
    def _methods(call: ast.Call) -> List[str]:
        for kw in call.keywords:
            if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple, ast.Set)):
                return [e.value.upper() for e in kw.value.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
        return []

    def _route(self, call: ast.Call, methods: List[str], handler: Any) -> None:
        kind, router = self._receiver(call.func)
        if not kind:
            return
        path_node = call.args[0] if call.args else next((kw.value for kw in call.keywords if kw.arg == "path"), None)
        text = self._text(path_node)
        if text is None:
            self.not_found.append({"file": self.relative, "line": call.lineno,
                                   "reason": "the route's path is not a string the code spells out"})
            return
        paths = [(text[0], text[1])]
        if text[1]:
            expanded = self._expand(path_node)
            if expanded:
                paths = [(p, False) for p in expanded]
        for path, templated in paths:
            for method in methods:
                route = {"method": method, "path": path, "templated": templated, "file": self.relative,
                         "line": call.lineno, "hidden": _hidden(call) or (router is not None and router.hidden),
                         **_handler_facts(handler, path)}
                if router is None:
                    self.app_routes.append(route)
                else:
                    router.routes.append(route)

    def _expand(self, node: ast.AST) -> Optional[List[str]]:
        """The concrete paths of an f-string whose run-time parts all read one loop variable over a
        literal list of dicts in this file (for t in TRANSITIONS: ... f"/{t['action']}"), or None."""
        if not isinstance(node, ast.JoinedStr):
            return None
        variable = None
        for value in node.values:
            if not isinstance(value, ast.FormattedValue) or self._text(value.value) is not None:
                continue
            part = value.value
            if not (isinstance(part, ast.Subscript) and isinstance(part.value, ast.Name)
                    and isinstance(part.slice, ast.Constant) and isinstance(part.slice.value, str)):
                return None
            if variable not in (None, part.value.id):
                return None
            variable = part.value.id
        items = self._loops.get(variable or "")
        if not items:
            return None
        paths = []
        for item in items:
            parts = []
            for value in node.values:
                if isinstance(value, ast.Constant):
                    parts.append(str(value.value))
                    continue
                known = self._text(value.value)
                if known is not None:
                    parts.append(known[0])
                    continue
                found = item.get(value.value.slice.value)
                if not isinstance(found, str):
                    return None
                parts.append(found)
            paths.append("".join(parts))
        return paths

    def _include(self, call: ast.Call) -> None:
        kind, into = self._receiver(call.func)
        if not kind or not call.args or not isinstance(call.args[0], ast.Name):
            return
        prefix = self._keyword_text(call, "prefix")
        included = self.scope.router(call.args[0].id)
        if included is not None:
            included.included.append((into, prefix))
        elif kind == "app":
            self.loose_includes.append((call.args[0].id, prefix))


def _loop_items(module: ast.Module) -> Dict[str, List[Dict[str, Any]]]:
    """Loop variable -> the items it takes, for `for <var> in <NAME>` where NAME is a module-level
    list of dicts written out in the file. A variable that loops over anything else is left out."""
    literals: Dict[str, List[Dict[str, Any]]] = {}
    for statement in module.body:
        if not (isinstance(statement, ast.Assign) and len(statement.targets) == 1
                and isinstance(statement.targets[0], ast.Name) and isinstance(statement.value, ast.List)):
            continue
        try:
            value = ast.literal_eval(statement.value)
        except ValueError:
            continue
        if value and all(isinstance(item, dict) for item in value):
            literals[statement.targets[0].id] = value
    loops: Dict[str, List[Dict[str, Any]]] = {}
    ambiguous: Set[str] = set()
    for node in ast.walk(module):
        if not (isinstance(node, (ast.For, ast.AsyncFor)) and isinstance(node.target, ast.Name)):
            continue
        name = node.target.id
        items = literals.get(node.iter.id) if isinstance(node.iter, ast.Name) else None
        if items is None or loops.get(name, items) is not items:
            ambiguous.add(name)
            continue
        loops[name] = items
    return {name: items for name, items in loops.items() if name not in ambiguous}


def _handler_facts(handler: Any, path: str) -> Dict[str, Any]:
    """The handler's name and docstring summary, and where its arguments come from, as far as
    their defaults and annotations say."""
    path_params = [part[1:-1].split(":")[0] for part in path.split("/") if part.startswith("{") and part.endswith("}")]
    facts: Dict[str, Any] = {"summary": "", "path_params": path_params, "query_params": [], "body": ""}
    if handler is None:
        return facts
    docstring = ast.get_docstring(handler) or ""
    facts["summary"] = docstring.strip().split("\n")[0]
    arguments = handler.args.args + handler.args.kwonlyargs
    defaults = [None] * (len(handler.args.args) - len(handler.args.defaults)) + list(handler.args.defaults)
    defaults += list(handler.args.kw_defaults)
    for argument, default in zip(arguments, defaults):
        if argument.arg in path_params or argument.arg in ("self", "cls"):
            continue
        source = _argument_source(argument.annotation, default)
        if source == "query":
            facts["query_params"].append(argument.arg)
        elif source in ("json", "form") and facts["body"] != "form":
            facts["body"] = source
    return facts


def _argument_source(annotation: Optional[ast.AST], default: Optional[ast.AST]) -> str:
    called = _name(default.func) if isinstance(default, ast.Call) else None
    if called in _FORM_DEFAULTS:
        return "form"
    if called in _JSON_DEFAULTS:
        return "json"
    if called in _NOT_QUERY_DEFAULTS:
        return ""
    if called == "Query":
        return "query"
    type_name = _name(annotation)
    if type_name in _INJECTED:
        return ""
    if type_name in _FORM_TYPES:
        return "form"
    if type_name in _JSON_TYPES:
        return "json"
    if annotation is None or type_name in _QUERY_TYPES:
        return "query"
    # Any other class is a request model (pydantic), read from the JSON body
    return "json"


def _join(mount: str, path: str) -> str:
    return (mount.rstrip("/") + path) or "/"


def _mounts(router: _Router, seen: Set[int]) -> List[str]:
    """The prefixes a router's routes are served under: one per place it is included in the app."""
    if id(router) in seen:
        return []
    seen = seen | {id(router)}
    found = []
    for into, prefix in router.included:
        if into is None:
            found.append(prefix + router.prefix)
            continue
        found.extend(outer + prefix + router.prefix for outer in _mounts(into, seen))
    return found


def code_routes(root: Path) -> Dict[str, List[Dict[str, Any]]]:
    """The routes the project's own code serves, and the ones a static read could not place."""
    readers: List[_FileReader] = []
    not_found: List[Dict[str, Any]] = []
    for path in _python_files(root):
        relative = path.relative_to(root).as_posix()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=relative)
        except (SyntaxError, UnicodeDecodeError, ValueError):
            continue   # kirak validate --code reports it
        reader = _FileReader(relative)
        reader.visit(tree)
        readers.append(reader)
        not_found.extend(reader.not_found)

    # A top-level router included into the app from another file, by its name
    by_name: Dict[str, List[_Router]] = {}
    for reader in readers:
        for router in reader.routers:
            if router.top_level:
                by_name.setdefault(router.name, []).append(router)
    for reader in readers:
        for name, prefix in reader.loose_includes:
            for router in by_name.get(name, []):
                router.included.append((None, prefix))

    routes: List[Dict[str, Any]] = []
    for reader in readers:
        routes.extend(reader.app_routes)
        for router in reader.routers:
            mounts = _mounts(router, set())
            if not router.routes:
                continue
            if not mounts:
                not_found.extend({"file": r["file"], "line": r["line"],
                                  "reason": f"its router '{router.name}' is never included in the app"}
                                 for r in router.routes)
                continue
            for mount in mounts:
                routes.extend(dict(r, path=_join(mount, r["path"])) for r in router.routes)
    return {"routes": routes, "not_found": not_found}

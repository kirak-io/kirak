# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
kirak.validation.code -- `kirak validate --code`: hook registrations, imports and custom
routes, found by reading the project's Python files.

    check_code(root, manifest, model_names, enabled) -> (problems, not_checked)

The files are parsed with `ast`; the project's code is never imported or run. Only names
written as string literals are checked. A registration whose model, event or path is
computed is listed in not_checked ({file, line, reason}), never reported as a problem.
Errors that only happen when the code runs stay with startup.

Skipped directories: hidden ones, virtual environments (is_virtual_env), tests, build output, and
nested projects (their own kirak.json). Custom routes are checked on the app object
(FastAPI() / create_kirak_app() assigned at module level); routes on an APIRouter are not,
since their final path is set where the router is included.
"""
from __future__ import annotations

import ast
import difflib
import importlib.util
import os
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from kirak.core.problems import Problem, error, warning

PYTHON_SYNTAX_ERROR = "python_syntax_error"
HOOK_UNKNOWN_EVENT = "hook_unknown_event"
HOOK_UNKNOWN_MODEL = "hook_unknown_model"
HOOK_NEVER_FIRES = "hook_never_fires"
HOOK_MODULE_NOT_ENABLED = "hook_module_not_enabled"
HOOK_MODULE_HAS_NO_HOOKS = "hook_module_has_no_hooks"
HOOK_DECORATOR_INCOMPLETE = "hook_decorator_incomplete"
HOOK_OUTSIDE_ON_KIRAK_READY = "hook_outside_on_kirak_ready"
IMPORT_NOT_FOUND = "import_not_found"
IMPORT_NOT_INSTALLED = "import_not_installed"
ROUTE_OVERRIDES_KIRAK = "route_overrides_kirak"
ROUTE_UNDER_KIRAK_PREFIX = "route_under_kirak_prefix"
AS_SYSTEM_IN_ROUTE = "as_system_in_route"

SKIPPED_DIRS = {"__pycache__", "node_modules", "site-packages", "tests", "test", "venv", "env", "build", "dist"}
VENV_MARKER = "pyvenv.cfg"   # venv, virtualenv, uv
CONDA_MARKER = "conda-meta"
MANIFEST_FILE = "kirak.json"
GRAPHQL_MODEL = "graphql"
APP_FACTORIES = {"FastAPI", "create_kirak_app"}
ROUTER_FACTORIES = {"APIRouter"}
ROUTE_METHODS = {"get": "GET", "post": "POST", "put": "PUT", "patch": "PATCH", "delete": "DELETE",
                 "head": "HEAD", "options": "OPTIONS"}
OPTIONAL_IMPORT_ERRORS = {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}
# The dict a lazy package's __getattr__ serves its names from (kirak/__init__.py).
LAZY_TABLE = "_LAZY"

# kirak/core/crud_router.py: the method of each CRUD route, mounted at <crud_prefix>/<model>/<op>.
CRUD_METHODS = {"fetch": "GET", "search": "GET", "count": "GET", "exists": "GET", "create": "POST",
                "update": "PUT", "upsert": "PUT", "delete": "DELETE", "destroy": "DELETE", "restore": "PATCH"}

_KIRAK_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# Facts the checks compare against
# ---------------------------------------------------------------------------

class _Facts:
    """What the project's code may name: models, modules and their hook events, Kirak's routes."""

    def __init__(self, manifest: Dict[str, Any], model_names: Iterable[str], enabled: Iterable[str]) -> None:
        from kirak.catalog import module as module_detail
        from kirak.catalog.specs import MODULES
        from kirak.catalog.specs.core import CRUD_OPERATIONS, GRAPHQL_OPERATION

        self.models: Set[str] = set(model_names)
        self.enabled = {m for m in enabled} | {m.name for m in MODULES if m.always_enabled}
        self.crud_events = {f"{when}_{op}" for op in CRUD_OPERATIONS for when in ("before", "after")}
        self.graphql_events = {f"{when}_{GRAPHQL_OPERATION}" for when in ("before", "after")}
        self.hook_model: Dict[str, Optional[str]] = {m.name: m.hook_model for m in MODULES}
        self.module_events: Dict[str, Set[str]] = {
            m.name: {e["name"] for e in module_detail(m.name, available_extras=[])["hook_events"]} for m in MODULES
        }
        self._routes(manifest)

    def _routes(self, manifest: Dict[str, Any]) -> None:
        routes = manifest.get("routes") if isinstance(manifest.get("routes"), dict) else {}
        docs = manifest.get("docs") if isinstance(manifest.get("docs"), dict) else {}
        crud = str(routes.get("crud_prefix") or "").rstrip("/")
        self.kirak_routes: List[Tuple[str, str]] = []   # (method, concrete path)
        for model in sorted(self.models):
            for op, method in CRUD_METHODS.items():
                self.kirak_routes.append((method, f"{crud}/{model}/{op}"))
        self.kirak_routes.append(("POST", f"{crud}/graphql"))
        if docs.get("enabled", True) is not False:
            self.kirak_routes.append(("GET", str(docs.get("path") or "/docs")))
        self.kirak_routes.append(("GET", "/openapi.json"))

        module_prefixes = routes.get("module_prefixes") if isinstance(routes.get("module_prefixes"), dict) else {}
        self.prefixes: Dict[str, str] = {"/admin": "admin", str(routes.get("auth_prefix") or "/auth"): "auth"}
        for name in sorted(self.enabled - {"auth"}):
            prefix = module_prefixes.get(name) or f"/{name}"
            if prefix:
                self.prefixes[prefix.rstrip("/")] = name

    def module_of_event(self, event: str) -> Optional[str]:
        for name in sorted(self.module_events):
            if event in self.module_events[name]:
                return name
        return None


def _did_you_mean(name: str, candidates: Iterable[str]) -> str:
    close = difflib.get_close_matches(name, sorted(candidates), n=1)
    return f" Did you mean '{close[0]}'?" if close else ""


def _literal(node: Optional[ast.AST]) -> Optional[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _first_arg(call: ast.Call, keyword: str) -> Tuple[bool, Optional[ast.AST]]:
    """(present, node) of the first positional argument, or of that keyword."""
    if call.args:
        return True, call.args[0]
    for kw in call.keywords:
        if kw.arg == keyword:
            return True, kw.value
    return False, None


# ---------------------------------------------------------------------------
# One file
# ---------------------------------------------------------------------------

class _FileChecker(ast.NodeVisitor):
    def __init__(self, facts: _Facts, imports: "_Imports", relative: str, path: Path) -> None:
        self.facts = facts
        self.imports = imports
        self.relative = relative
        self.path = path
        self.problems: List[Problem] = []
        self.not_checked: List[Dict[str, Any]] = []
        self._function_depth = 0
        self._route_depth = 0   # > 0 inside a route handler (on the app or an APIRouter)
        self._optional_imports = 0
        self._apps: Set[str] = set()
        self._routers: Set[str] = set()

    # -- reporting --

    def _error(self, code: str, message: str, node: ast.AST) -> None:
        self.problems.append(error(code, message, self.relative, str(node.lineno)))

    def _warning(self, code: str, message: str, node: ast.AST) -> None:
        self.problems.append(warning(code, message, self.relative, str(node.lineno)))

    def _skip(self, node: ast.AST, reason: str) -> None:
        self.not_checked.append({"file": self.relative, "line": node.lineno, "reason": reason})

    # -- scopes --

    def visit_Module(self, node: ast.Module) -> None:
        self._find_apps(node)
        self.generic_visit(node)

    def _function(self, node: ast.AST) -> None:
        decorators = getattr(node, "decorator_list", [])
        for decorator in decorators:
            self._check_decorator(decorator)
            self.visit(decorator)
        is_route = any(self._is_route_decorator(d) for d in decorators)
        self._function_depth += 1
        self._route_depth += is_route
        for child in ast.iter_child_nodes(node):
            if child not in decorators:
                self.visit(child)
        self._route_depth -= is_route
        self._function_depth -= 1

    def _is_route_decorator(self, decorator: ast.AST) -> bool:
        return (isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute)
                and (decorator.func.attr in ROUTE_METHODS or decorator.func.attr == "api_route")
                and self._route_receiver(decorator.func) is not None)

    visit_FunctionDef = _function
    visit_AsyncFunctionDef = _function
    visit_Lambda = _function

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for decorator in node.decorator_list:
            self._check_decorator(decorator)
        self.generic_visit(node)

    def visit_Try(self, node: ast.Try) -> None:
        optional = any(self._catches_import_error(h) for h in node.handlers)
        self._optional_imports += optional
        for statement in node.body:
            self.visit(statement)
        self._optional_imports -= optional
        for child in node.handlers + node.orelse + node.finalbody:
            self.visit(child)

    visit_TryStar = visit_Try

    @staticmethod
    def _catches_import_error(handler: ast.ExceptHandler) -> bool:
        if handler.type is None:
            return True
        types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
        return any(isinstance(t, ast.Name) and t.id in OPTIONAL_IMPORT_ERRORS for t in types)

    # -- imports --

    def visit_Import(self, node: ast.Import) -> None:
        if self._optional_imports:
            return
        for alias in node.names:
            self._report_import(node, self.imports.check_module(alias.name, self.path))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if self._optional_imports:
            return
        names = [alias.name for alias in node.names]
        self._report_import(node, self.imports.check_from(node.module, node.level, names, self.path))

    def _report_import(self, node: ast.AST, result: Optional[Tuple[str, str]]) -> None:
        if result is None:
            return
        code, message = result
        if code == IMPORT_NOT_FOUND:
            self._error(code, message, node)
        else:
            self._warning(code, message, node)

    # -- hooks --

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        if self._route_depth and _called_name(func) == "as_system":
            self._warning(AS_SYSTEM_IN_ROUTE, (
                "as_system() in a route runs the caller's request as Kirak itself: it can return other "
                "users' rows wherever a model's access lists system, and skips field-level hiding. A "
                "route's Kirak calls already run as its caller; if one is refused, fix the model's "
                "access rules instead. Keep as_system() for work no user owns (jobs, hooks, startup)."
            ), node)
        if isinstance(func, ast.Attribute) and func.attr == "hook":
            self._check_hook(node)
        elif isinstance(func, ast.Attribute) and func.attr == "add_api_route":
            self._check_route_call(node)
        self.generic_visit(node)

    def _hook_target(self, hook_call_receiver: ast.AST) -> Tuple[Optional[str], Optional[ast.Call], bool]:
        """(module name or None for the CRUD engine, the .on() call or None, is a Kirak hook)."""
        on_call = None
        target = hook_call_receiver
        if isinstance(target, ast.Call) and isinstance(target.func, ast.Attribute) and target.func.attr == "on":
            on_call = target
            target = target.func.value
        if isinstance(target, ast.Attribute) and target.attr in self.facts.hook_model:
            return target.attr, on_call, True
        return None, on_call, on_call is not None

    def _check_hook(self, call: ast.Call) -> None:
        module, on_call, is_kirak = self._hook_target(call.func.value)
        if not is_kirak:
            return
        if self._function_depth == 0:
            self._warning(HOOK_OUTSIDE_ON_KIRAK_READY, (
                "Hook registered when the file is imported. Register hooks in on_kirak_ready (or a function it "
                "calls) so they are in place before the first request."
            ), call)
        present, event_node = _first_arg(call, "hook_type")
        if not present:
            self._error(HOOK_DECORATOR_INCOMPLETE, "hook() needs the event name, e.g. .hook(\"after_create\").", call)
            return
        event = _literal(event_node)
        if event is None:
            self._skip(call, "hook event is not a string literal")
            return
        if module is not None:
            self._check_module_hook(call, module, on_call, event)
        else:
            self._check_crud_hook(call, on_call, event)

    def _check_module_hook(self, call: ast.Call, module: str, on_call: Optional[ast.Call], event: str) -> None:
        facts = self.facts
        hook_model = facts.hook_model[module]
        if hook_model is None:
            self._error(HOOK_MODULE_HAS_NO_HOOKS, f"The {module} module fires no hooks.", call)
            return
        if module not in facts.enabled:
            self._warning(HOOK_MODULE_NOT_ENABLED, (
                f"kirak.json does not enable the {module} module, so its routes are not mounted and this hook "
                f"fires only when your code calls the module."
            ), call)
        if on_call is not None:
            present, model_node = _first_arg(on_call, "model_name")
            model = _literal(model_node) if present else hook_model
            if present and model is None:
                self._skip(call, "hook model is not a string literal")
                return
            if model != hook_model:
                self._error(HOOK_NEVER_FIRES, (
                    f"The {module} module fires its hooks on '{hook_model}', so a hook on '{model}' never runs. "
                    f"Use kirak.{module}.hook(\"{event}\")."
                ), call)
                return
        if event in facts.module_events[module]:
            return
        if event in facts.crud_events:
            hint = " CRUD events are registered on a model: kirak.on(\"<model>\").hook(...)."
        else:
            hint = _did_you_mean(event, facts.module_events[module])
        self._error(HOOK_UNKNOWN_EVENT, f"The {module} module has no hook event '{event}'.{hint}", call)

    def _check_crud_hook(self, call: ast.Call, on_call: ast.Call, event: str) -> None:
        facts = self.facts
        present, model_node = _first_arg(on_call, "model_name")
        if not present:
            self._error(HOOK_UNKNOWN_MODEL, "kirak.on() needs a model name, e.g. kirak.on(\"posts\").", call)
            return
        model = _literal(model_node)
        if model is None:
            self._skip(call, "hook model is not a string literal")
            return
        if model == GRAPHQL_MODEL:
            if event not in facts.graphql_events:
                self._error(HOOK_UNKNOWN_EVENT, (
                    f"'graphql' takes only {', '.join(sorted(facts.graphql_events))}, not '{event}'."
                ), call)
            return
        if event not in facts.crud_events:
            owner = facts.module_of_event(event)
            if owner is not None:
                self._error(HOOK_NEVER_FIRES, (
                    f"'{event}' is a {owner} module event; the {owner} module does not run hooks registered "
                    f"with kirak.on(...), so this one never runs. Use kirak.{owner}.hook(\"{event}\")."
                ), call)
                return
            self._error(HOOK_UNKNOWN_EVENT, (
                f"'{event}' is not a CRUD hook event.{_did_you_mean(event, facts.crud_events)}"
            ), call)
            return
        if model not in facts.models:
            self._error(HOOK_UNKNOWN_MODEL, (
                f"No model '{model}' (the project's models and the built-in models of enabled modules)."
                f"{_did_you_mean(model, facts.models)}"
            ), call)

    def _check_decorator(self, decorator: ast.AST) -> None:
        # @kirak.on("posts").hook  (no call): the function becomes the event name.
        if isinstance(decorator, ast.Attribute) and decorator.attr == "hook":
            _, _, is_kirak = self._hook_target(decorator.value)
            if is_kirak:
                self._error(HOOK_DECORATOR_INCOMPLETE, (
                    "@...hook is missing the event: write @...hook(\"<event>\")."
                ), decorator)
            return
        if not (isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute)):
            return
        attr = decorator.func.attr
        if attr == "on":
            self._check_on_decorator(decorator)
        elif attr == "api_route":
            self._check_route(decorator, self._methods(decorator) or {"GET"})
        elif attr in ROUTE_METHODS:
            self._check_route(decorator, {ROUTE_METHODS[attr]})

    def _check_on_decorator(self, decorator: ast.Call) -> None:
        # @kirak.on("posts")  (no .hook): the builder is not a decorator.
        target = decorator.func.value
        model = _literal(decorator.args[0]) if decorator.args else None
        is_module = isinstance(target, ast.Attribute) and target.attr in self.facts.hook_model
        if is_module or model in self.facts.models or model == GRAPHQL_MODEL:
            self._error(HOOK_DECORATOR_INCOMPLETE, (
                "@...on(...) is not a decorator: add the event, e.g. @kirak.on(\"posts\").hook(\"after_create\")."
            ), decorator)

    # -- routes --

    def _find_apps(self, module: ast.Module) -> None:
        for statement in module.body:
            if not (isinstance(statement, ast.Assign) and isinstance(statement.value, ast.Call)):
                continue
            func = statement.value.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
            targets = {t.id for t in statement.targets if isinstance(t, ast.Name)}
            if name in APP_FACTORIES:
                self._apps |= targets
            elif name in ROUTER_FACTORIES:
                self._routers |= targets

    def _route_receiver(self, func: ast.AST) -> Optional[str]:
        """'app', 'router' or None for a call's receiver."""
        if not (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)):
            return None
        if func.value.id in self._apps:
            return "app"
        if func.value.id in self._routers:
            return "router"
        return None

    def _check_route_call(self, call: ast.Call) -> None:
        self._check_route(call, self._methods(call) or {"GET"})

    @staticmethod
    def _methods(call: ast.Call) -> Set[str]:
        for kw in call.keywords:
            if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple, ast.Set)):
                return {str(_literal(e)).upper() for e in kw.value.elts if _literal(e)}
        return set()

    def _check_route(self, call: ast.Call, methods: Set[str]) -> None:
        receiver = self._route_receiver(call.func)
        if receiver is None:
            return
        if receiver == "router":
            return   # its final path is set where the router is included
        present, path_node = _first_arg(call, "path")
        path = _literal(path_node) if present else None
        if path is None:
            self._skip(call, "route path is not a string literal")
            return
        overridden = [(m, p) for m, p in self.facts.kirak_routes if m in methods and _path_matches(path, p)]
        if overridden:
            method, kirak_path = overridden[0]
            self._warning(ROUTE_OVERRIDES_KIRAK, (
                f"Custom route {method} {path} answers Kirak's {method} {kirak_path}: custom routes are "
                f"registered before Kirak's, so yours replaces it (and its access rules). Use another path."
            ), call)
            return
        for prefix, owner in sorted(self.facts.prefixes.items(), key=lambda item: -len(item[0])):
            if path == prefix or path.startswith(prefix + "/"):
                self._warning(ROUTE_UNDER_KIRAK_PREFIX, (
                    f"Custom route {path} is under {prefix}, where Kirak mounts the {owner} routes. Yours is "
                    f"registered first, so it replaces any Kirak route with the same method and path. Use a "
                    f"path outside Kirak's prefixes."
                ), call)
                return


def _called_name(func: ast.AST) -> Optional[str]:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _path_matches(pattern: str, concrete: str) -> bool:
    """Whether a route path with {params} matches a concrete path, as Starlette matches."""
    pattern_parts = pattern.rstrip("/").split("/")
    concrete_parts = concrete.rstrip("/").split("/")
    for index, part in enumerate(pattern_parts):
        if part.startswith("{") and part.endswith("}") and part[1:-1].endswith(":path"):
            return index < len(concrete_parts)
        if index >= len(concrete_parts):
            return False
        if part.startswith("{") and part.endswith("}"):
            continue
        if part != concrete_parts[index]:
            return False
    return len(pattern_parts) == len(concrete_parts)


# ---------------------------------------------------------------------------
# Imports, resolved from files alone
# ---------------------------------------------------------------------------

def _holds(folder: Path, top: str) -> bool:
    return (folder / f"{top}.py").is_file() or (folder / top).is_dir()


class _Imports:
    """Resolves imports to files without importing them: kirak from its package, the project's
    own modules from the project, third-party packages by spec lookup of their top-level name."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._names: Dict[Path, Optional[Set[str]]] = {}
        self._installed: Dict[str, bool] = {}
        self._reported: Set[str] = set()   # missing packages are reported once, at the first import

    def _base(self, top: str) -> Optional[Path]:
        """The directory that holds `top`, or None when it is not the project's or kirak's.
        The project root is the only project directory on the import path when the app runs."""
        if top == "kirak":
            return _KIRAK_ROOT
        if _holds(self.root, top):
            return self.root
        return None

    def _misplaced(self, dotted: str, importer: Path) -> Optional[str]:
        """The import that works for a project module imported as if its folder were on the
        import path (next to the importer, or in src/), or None when there is no such module."""
        top = dotted.split(".")[0]
        for folder in (importer.parent, self.root / "src"):
            if folder != self.root and folder.is_relative_to(self.root) and _holds(folder, top):
                package = ".".join(folder.relative_to(self.root).parts)
                return f"{package}.{dotted}"
        return None

    @staticmethod
    def _locate(base: Path, dotted: str) -> Optional[Path]:
        """The module file (or package __init__.py, or namespace directory) of dotted under base."""
        path = base.joinpath(*dotted.split("."))
        if path.with_suffix(".py").is_file():
            return path.with_suffix(".py")
        if (path / "__init__.py").is_file():
            return path / "__init__.py"
        if path.is_dir():
            return path
        return None

    def _top_level_names(self, module_file: Path) -> Optional[Set[str]]:
        """Names a module binds at top level; None when any name may exist (__getattr__, import *)."""
        if module_file not in self._names:
            try:
                tree = ast.parse(module_file.read_text(encoding="utf-8-sig"))
                self._names[module_file] = _bound_names(tree.body)
            except (SyntaxError, ValueError, OSError):
                self._names[module_file] = None
        return self._names[module_file]

    def _installed_top(self, top: str) -> bool:
        if top not in self._installed:
            try:
                self._installed[top] = importlib.util.find_spec(top) is not None
            except (ImportError, ValueError):
                self._installed[top] = False
        return self._installed[top]

    def _resolve(self, dotted: str, importer: Path) -> Tuple[Optional[Path], Optional[Tuple[str, str]]]:
        """(module file, problem) for an absolute import; (None, None) when it is not checked."""
        top = dotted.split(".")[0]
        if top == "__future__" or top in sys.stdlib_module_names:
            return None, None
        base = self._base(top)
        if base is None:
            if self._installed_top(top) or top in self._reported:
                return None, None
            working = self._misplaced(dotted, importer)
            if working:
                return None, (IMPORT_NOT_FOUND, (
                    f"No module '{dotted}' at the project root, which is where imports start when the app runs; "
                    f"import it as '{working}'."
                ))
            self._reported.add(top)
            return None, (IMPORT_NOT_INSTALLED, (
                f"'{top}' is not installed in this Python; install it where the app runs (or ignore this if it is)."
            ))
        found = self._locate(base, dotted)
        if found is None:
            owner = "kirak" if top == "kirak" else "the project"
            return None, (IMPORT_NOT_FOUND, f"No module '{dotted}' in {owner}.")
        return found, None

    def check_module(self, dotted: str, importer: Path) -> Optional[Tuple[str, str]]:
        return self._resolve(dotted, importer)[1]

    def check_from(self, module: Optional[str], level: int, names: List[str], importer: Path) -> Optional[Tuple[str, str]]:
        if level:
            base = importer.parent
            for _ in range(level - 1):
                base = base.parent
            found = self._locate(base, module) if module else (base / "__init__.py" if (base / "__init__.py").is_file() else base)
            label = "." * level + (module or "")
            if found is None:
                return IMPORT_NOT_FOUND, f"No module '{label}' relative to this file."
        else:
            found, problem = self._resolve(module or "", importer)
            if found is None:
                return problem
            label = module or ""
        for name in names:
            if name == "*" or self._has_name(found, name):
                continue
            return IMPORT_NOT_FOUND, f"'{label}' has no name '{name}'."
        return None

    def _has_name(self, module_file: Path, name: str) -> bool:
        package_dir = module_file if module_file.is_dir() else module_file.parent if module_file.name == "__init__.py" else None
        if package_dir is not None and ((package_dir / f"{name}.py").is_file() or (package_dir / name).is_dir()):
            return True
        if module_file.is_dir():
            return False
        names = self._top_level_names(module_file)
        return names is None or name in names


def _lazy_table(statement: ast.stmt) -> Optional[Set[str]]:
    """The keys of `_LAZY = {"name": ...}`, the table a module's __getattr__ serves names from
    (kirak, kirak.core, kirak.ai), or None when the statement is not one."""
    if not (isinstance(statement, ast.Assign) and isinstance(statement.value, ast.Dict)):
        return None
    if [getattr(t, "id", None) for t in statement.targets] != [LAZY_TABLE]:
        return None
    keys = statement.value.keys
    if not all(isinstance(k, ast.Constant) and isinstance(k.value, str) for k in keys):
        return None
    return {k.value for k in keys}


def _bound_names(statements: List[ast.stmt]) -> Optional[Set[str]]:
    """Top-level names bound by these statements (descending into if / try / with blocks). A
    module with __getattr__ may have any name, unless it serves them from a _LAZY table."""
    names: Set[str] = set()
    lazy: Optional[Set[str]] = None
    has_getattr = False
    for statement in statements:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(statement.name)
            if statement.name == "__getattr__":
                has_getattr = True
        elif isinstance(statement, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
            for target in targets:
                names |= {n.id for n in ast.walk(target) if isinstance(n, ast.Name)}
            lazy = _lazy_table(statement) or lazy
        elif isinstance(statement, ast.Import):
            names |= {(a.asname or a.name).split(".")[0] for a in statement.names}
        elif isinstance(statement, ast.ImportFrom):
            if any(a.name == "*" for a in statement.names):
                return None
            names |= {a.asname or a.name for a in statement.names}
        else:
            for block in ("body", "orelse", "finalbody", "handlers"):
                inner = getattr(statement, block, None)
                if not isinstance(inner, list):
                    continue
                if block == "handlers":
                    inner = [s for handler in inner for s in handler.body]
                nested = _bound_names(inner)
                if nested is None:
                    return None
                names |= nested
    if not has_getattr:
        return names
    return None if lazy is None else names | lazy


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def is_virtual_env(folder: Path) -> bool:
    """Whether the folder is a Python virtual environment, whatever its name. `kirak deploy` leaves these out too."""
    return (folder / VENV_MARKER).is_file() or (folder / CONDA_MARKER).is_dir()


def _python_files(root: Path) -> List[Path]:
    files = []
    for directory, dirnames, filenames in os.walk(root):
        here = Path(directory)
        # A directory with its own kirak.json is another project.
        dirnames[:] = sorted(
            d for d in dirnames
            if not d.startswith(".") and d not in SKIPPED_DIRS
            and not is_virtual_env(here / d) and not (here / d / MANIFEST_FILE).is_file()
        )
        files.extend(here / f for f in sorted(filenames) if f.endswith(".py"))
    return files


def check_code(
    root: Path, manifest: Dict[str, Any], model_names: Iterable[str], enabled: Iterable[str],
) -> Tuple[List[Problem], List[Dict[str, Any]]]:
    """Every problem in the project's Python files, and the registrations that could not be checked."""
    facts = _Facts(manifest, model_names, enabled)
    imports = _Imports(root)
    problems: List[Problem] = []
    not_checked: List[Dict[str, Any]] = []
    for path in _python_files(root):
        relative = path.relative_to(root).as_posix()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=relative)
        except SyntaxError as exc:
            problems.append(error(PYTHON_SYNTAX_ERROR, f"Python syntax error: {exc.msg}.", relative, str(exc.lineno or "")))
            continue
        except (UnicodeDecodeError, ValueError) as exc:
            problems.append(error(PYTHON_SYNTAX_ERROR, f"Not readable as UTF-8 Python source: {exc}.", relative))
            continue
        checker = _FileChecker(facts, imports, relative, path)
        checker.visit(tree)
        problems.extend(checker.problems)
        not_checked.extend(checker.not_checked)
    return problems, not_checked

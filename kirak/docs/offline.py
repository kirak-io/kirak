# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
The HTTP API of a project, read from its files without starting it. Internal.

describe_project() builds the app the way a Worker does at import (kirak.core.runtime
build_at_import): Kirak, prepare() and mount_routers() with no database, no provider
instance and none of the project's own code, then reads the same ApiSurface GET /docs
renders, with the parameters, request bodies and answers openapi.json publishes. So the
routes that depend on kirak.json and the models (each model's CRUD operations, social
sign-in per provider, an agent's routes, routes.module_prefixes, the instance names a
parameter takes) are the ones the running app will mount. The project's own routes are
read from its Python files without running them (kirak.docs.code_routes).

It changes its process: the working directory, the environment (a throwaway value for each
required secret that is not set) and logging (to stderr, so nothing is written under the
project). Call it in a process of its own, as Studio does:

    python -I -c "import json, sys; from kirak.docs.offline import describe_project;
                  print(json.dumps(describe_project(sys.argv[1])))" <project dir>
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

_SCHEMA_REF = "#/components/schemas/"
_PARAMETER_REF = "#/components/parameters/"
_MAX_REF_DEPTH = 8
_CONVERTER = re.compile(r":[^}]+}")


def _placeholder_secrets(root: Path) -> None:
    """Set every required variable that is not set: the app is built, never run, so no value is used."""
    from kirak.catalog import env_requirements
    from kirak.catalog.env import development_value

    variables, _problems = env_requirements(root)
    for variable in variables:
        if variable["required"] and not os.environ.get(variable["name"]):
            os.environ[variable["name"]] = development_value(variable)


def _resolve(schema: Any, components: Dict[str, Any], depth: int = 0) -> Any:
    """The schema with each $ref to a component written in place; a cycle stops at _MAX_REF_DEPTH."""
    if isinstance(schema, list):
        return [_resolve(item, components, depth) for item in schema]
    if not isinstance(schema, dict):
        return schema
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith(_SCHEMA_REF):
        if depth >= _MAX_REF_DEPTH:
            return {}
        return _resolve(components.get(ref[len(_SCHEMA_REF):], {}), components, depth + 1)
    return {key: _resolve(value, components, depth) for key, value in schema.items()}


def _json_schema(document: Dict[str, Any], described: Any) -> Any:
    """The schema of a request body or response in openapi.json, $refs written in place, or None."""
    content = (described or {}).get("content") or {}
    for media in content.values():
        if "schema" in media:
            return _resolve(media["schema"], document.get("components", {}).get("schemas", {}))
    return None


def _parameter(document: Dict[str, Any], parameter: Dict[str, Any]) -> Dict[str, Any]:
    """A path or query parameter as openapi.json describes it, its $refs written in place."""
    components = document.get("components", {})
    ref = parameter.get("$ref")
    if isinstance(ref, str) and ref.startswith(_PARAMETER_REF):
        parameter = components.get("parameters", {}).get(ref[len(_PARAMETER_REF):], {})
    return {
        "name": parameter.get("name"),
        "in": parameter.get("in"),
        "required": bool(parameter.get("required")),
        "description": parameter.get("description", ""),
        "schema": _resolve(parameter.get("schema") or {}, components.get("schemas", {})),
    }


def _described(document: Dict[str, Any], method: str, path: str) -> Dict[str, Any]:
    """What openapi.json says about one route: its parameters, request body (and its media type) and answer."""
    # openapi.json drops Starlette's path converters: /rate-limits/{key:path} -> /rate-limits/{key}
    described = document["paths"].get(_CONVERTER.sub("}", path), {}).get(method.lower()) or {}
    content = (described.get("requestBody") or {}).get("content") or {}
    return {
        "parameters": [_parameter(document, p) for p in described.get("parameters") or []],
        "content_type": next(iter(content), None),
        "request_schema": _json_schema(document, described.get("requestBody")),
        "response_schema": _json_schema(document, (described.get("responses") or {}).get("200")),
        "openapi_summary": described.get("summary", ""),
    }


def _endpoint(endpoint: Any, document: Dict[str, Any]) -> Dict[str, Any]:
    facts = _described(document, endpoint.method, endpoint.path)
    facts.pop("openapi_summary")
    return {
        "method": endpoint.method,
        "path": endpoint.path,
        "summary": endpoint.summary,
        "operation": endpoint.operation,
        "path_params": list(endpoint.path_params),
        "query_params": list(endpoint.query_params),
        "body": endpoint.body,
        **facts,
    }


def _crud(surface: Any, document: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The CRUD routes of each model, as openapi.json lists them: only the operations the model
    has, under the CRUD prefix and the model's slug; and the GraphQL endpoint."""
    if surface.crud_prefix is None:
        return None
    models = []
    for model in surface.models:
        endpoints = []
        for op, method, template in surface.crud_operations:
            if op not in model.operations:
                continue
            path = template.replace("{model}", model.slug)
            facts = _described(document, method, path)
            endpoints.append({
                "method": method,
                "path": path,
                "summary": facts.pop("openapi_summary"),
                "operation": op,
                "path_params": [],
                "query_params": [p["name"] for p in facts["parameters"] if p["in"] == "query"],
                "body": "json" if facts["content_type"] else "",
                **facts,
            })
        models.append({"name": model.name, "slug": model.slug, "endpoints": endpoints})
    graphql = _endpoint(surface.graphql, document) if surface.graphql is not None else None
    return {"prefix": surface.crud_prefix, "models": models, "graphql": graphql}


def _build(root: Path) -> Tuple[Any, Any]:
    """(app, its ApiSurface): the project's app built as at import, never started."""
    os.chdir(root)  # kirak.json and agents/ are read from the working directory, as at startup
    _placeholder_secrets(root)

    from fastapi import FastAPI

    from kirak.core.base_module import LOG_OUTPUT_STDOUT, configure_log_output
    from kirak.core.runtime import set_build_at_import
    from kirak.docs.surface import build_api_surface
    from kirak.kirak_instance import Kirak, enabled_modules

    set_build_at_import()
    # A root logger with a handler is left alone (configure_app_logger), so no logs/ directory
    logging.getLogger().addHandler(logging.StreamHandler(sys.stderr))
    app = FastAPI()
    # Log lines go to stdout, which the caller reads as the answer
    with contextlib.redirect_stdout(sys.stderr):
        kirak = Kirak(app=app, models_path=str(root / "models"), enable_middleware=False)
        configure_log_output(LOG_OUTPUT_STDOUT)  # before prepare() makes the module loggers
        kirak.prepare()
        kirak.mount_routers(modules=enabled_modules(kirak))
        return app, build_api_surface(kirak, app)


def describe_built(app: Any, surface: Any, custom: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """What a typed client of a built app needs (kirak.docs.client_types)."""
    from kirak.docs.client_types import client_description
    from kirak.docs.markdown import _is_system
    from kirak.docs.openapi import build_openapi

    document = build_openapi(app, surface)
    modules = {name: [(e, _described(document, e.method, e.path)) for e in endpoints]
               for name, endpoints in surface.modules.items() if not _is_system(name)}
    return client_description(surface, modules, custom)


def describe_client(root: Union[str, Path]) -> Dict[str, Any]:
    """What a typed client of the project's API needs (kirak.docs.client_types), read like
    describe_project and with the same effects on its process."""
    from kirak.docs.code_routes import code_routes

    root = Path(root).resolve()
    app, surface = _build(root)
    with contextlib.redirect_stdout(sys.stderr):
        return describe_built(app, surface, code_routes(root)["routes"])


def describe_project(root: Union[str, Path]) -> Dict[str, Any]:
    """The project's HTTP API:

        {"modules": [{"name", "summary", "system", "endpoints": [...]}],   in mount order
         "crud": {"prefix", "models": [{"name", "slug", "endpoints"}], "graphql"} or null,
         "custom": {"routes": [...], "not_found": [...]},                  kirak.docs.code_routes
         "mcp_servers": [{"name", "path", "description", "access", "tools"}]}

    system is true for the routes of operators and tooling (admin, scheduler, monitoring),
    which GET /docs names but does not list. An endpoint's parameters are its path and query
    parameters (an instance name's lists the configured names as its enum), content_type the
    media type of its request body, request_schema that body and response_schema its 200
    answer, as the app's openapi.json describes them ($refs written in place), or null. crud
    is null when the CRUD routes are not mounted. Raises what the app's startup would raise on
    an invalid kirak.json, models or agents file.
    """
    root = Path(root).resolve()
    app, surface = _build(root)

    from kirak.catalog.specs import MODULES_BY_NAME
    from kirak.docs.code_routes import code_routes
    from kirak.docs.markdown import _ADMIN_SUMMARY, _is_system
    from kirak.docs.openapi import build_openapi

    with contextlib.redirect_stdout(sys.stderr):
        document = build_openapi(app, surface)

    modules: List[Dict[str, Any]] = []
    for name, endpoints in surface.modules.items():
        spec = MODULES_BY_NAME.get(name)
        modules.append({
            "name": name,
            "summary": spec.summary if spec is not None else _ADMIN_SUMMARY,
            "system": _is_system(name),
            "endpoints": [_endpoint(e, document) for e in endpoints],
        })
    return {
        "modules": modules,
        "crud": _crud(surface, document),
        "custom": code_routes(root),
        "mcp_servers": [asdict(server) for server in surface.mcp_servers],
    }

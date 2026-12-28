# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
kirak integrations -- the project's integration instances (kirak.json "integrations").

    kirak integrations list [--json]      each instance: type, profile, and whether its secret is set
    kirak integrations check NAME [--json]  the instance's own credentials, checked live with its provider

Reads the project's files and the environment with the project's .env, like `kirak validate`. It needs no database and no running app.
A user's connection is checked through the app: POST /integrations/{name}/connections/{id}/check.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple

import typer

from kirak.catalog.env import instance_secrets
from kirak.catalog.project import read_manifest
from kirak.catalog.types import SecretSpec
from kirak.catalog.specs import integrations as integration_specs
from kirak.cli import output
from kirak.cli.project import developer_env, developer_redactor, require_project_root
from kirak.core.problems import ERROR, Problem, UsageError
from kirak.core.provider_check import FAILED

app = typer.Typer(help="Integration instances (integrations in kirak.json).", no_args_is_help=True)

ENV_PREFIX = "KIRAK_INTEGRATION"
MANIFEST_FILE = "kirak.json"
_SPECS = {spec.type: spec for spec in integration_specs.PROVIDERS}

INTEGRATION_NOT_DECLARED = "integration_not_declared"
INTEGRATION_TYPE_UNKNOWN = "integration_type_unknown"


def _instances(root: Path) -> Dict[str, Dict[str, Any]]:
    # As the app reads it: kirak.local.json merged in, and a type taken from the instance's profile.
    manifest = read_manifest(root, [])
    from kirak.core import http
    http.set_user_agent(http.user_agent_for(str(manifest.get("title") or ""), str(manifest.get("version") or ""),
                                            str(manifest.get("base_url") or ""),
                                            str(manifest.get("project_name") or "")))
    section = manifest.get("integrations") or {}
    return {name: cfg for name, cfg in (section.get("providers") or {}).items() if isinstance(cfg, dict)}


def _env_name(instance: str, field: str) -> str:
    return f"{ENV_PREFIX}_{instance}_{field}".upper()


def _secrets(root: Path, cfg: Dict[str, Any]) -> Tuple[SecretSpec, ...]:
    """The secrets the instance reads, as `kirak env` lists them."""
    spec = _SPECS.get(cfg.get("type"))
    return instance_secrets(spec, root, cfg) if spec else ()


def _secret_fields(root: Path, cfg: Dict[str, Any]) -> Tuple[str, ...]:
    return tuple(secret.name for secret in _secrets(root, cfg))


def _secrets_from_env(root: Path, name: str, cfg: Dict[str, Any]) -> Dict[str, str]:
    env = developer_env(root)
    values = {}
    for field in _secret_fields(root, cfg):
        value = env.get(_env_name(name, field))
        if value:
            values[field] = value
    return values


def _facts(root: Path) -> List[Dict[str, Any]]:
    env = developer_env(root)
    rows = []
    for name, cfg in _instances(root).items():
        rows.append({
            "name": name,
            "type": cfg.get("type"),
            "profile": cfg.get("profile"),
            "key_owner": cfg.get("key_owner"),
            "secrets": {secret.name: {"env_var": _env_name(name, secret.name),
                                      "set": bool(env.get(_env_name(name, secret.name))),
                                      "required": secret.required, "label": secret.label, "where": secret.where}
                        for secret in _secrets(root, cfg)},
        })
    return rows


def _render_list(data: Dict[str, Any]) -> str:
    rows = data["integrations"]
    if not rows:
        return "No integrations are declared in kirak.json."
    lines = []
    for row in rows:
        secrets = ", ".join(f"{field} {'set' if s['set'] else 'NOT SET'}" for field, s in row["secrets"].items())
        profile = f" profile={row['profile']}" if row["profile"] else ""
        owner = f" key_owner={row['key_owner']}" if row["key_owner"] else ""
        lines.append(f"{row['name']}  {row['type']}{profile}{owner}  {secrets or 'no secrets'}")
        lines.extend(f"    {field}: {s['label']}, {s['where']}" for field, s in row["secrets"].items()
                     if s["where"] and not s["set"])
    return "\n".join(lines)


@app.command("list")
def list_command(json_output: bool = typer.Option(False, "--json", help="Print the facts as JSON.")) -> None:
    """The project's integration instances, with the secrets each one needs and whether they are set."""
    output.run("integrations list", json_output, lambda: ({"integrations": _facts(require_project_root())}, []),
               _render_list, developer_redactor)


def _provider_for(root: Path, name: str) -> Any:
    """The instance as the module builds it: its profile's facts under kirak.json's values, with its secrets
    from the environment. The module is a stand-in that reads the project's profiles only."""
    from kirak.integrations.integrations import IntegrationsModule
    from kirak.integrations.providers.registry import create_integrations_registry

    cfg = _instances(root).get(name)
    if cfg is None:
        raise UsageError(INTEGRATION_NOT_DECLARED, f"No integration named '{name}' is declared in kirak.json")
    manifest = json.loads((root / MANIFEST_FILE).read_text(encoding="utf-8-sig"))
    routes = manifest.get("routes") or {}
    stand_in = IntegrationsModule.__new__(IntegrationsModule)
    # base_url and the route prefix give the callback URL, which the live check sends to the provider.
    stand_in._kirak_instance = SimpleNamespace(manifest=SimpleNamespace(
        _path=str(root / MANIFEST_FILE), base_url=manifest.get("base_url") or "",
        routes=SimpleNamespace(module_prefixes=routes.get("module_prefixes") or {})))
    registry = create_integrations_registry()
    if not registry.has(cfg.get("type")):
        raise UsageError(INTEGRATION_TYPE_UNKNOWN, f"'{name}' has type '{cfg.get('type')}', which is not an integration "
                         "type (oauth2 or api_key)")
    cls = registry.resolve(cfg.get("type"))
    return cls({**cfg, **_secrets_from_env(root, name, cfg), "name": name}, stand_in)


def _check_facts(name: str) -> output.Result:
    provider = _provider_for(require_project_root(), name)
    result = asyncio.run(provider.check(live=True))
    data = {"name": name, "status": result.status, "code": result.code, "message": result.message}
    problems = [Problem(ERROR, result.code, result.message)] if result.status == FAILED else []
    return data, problems


def _render_check(data: Dict[str, Any]) -> str:
    code = f" ({data['code']})" if data["code"] else ""
    return f"{data['name']}: {data['status']}{code} - {data['message']}"


@app.command("check")
def check_command(
    name: str = typer.Argument(..., help="The instance name from kirak.json."),
    json_output: bool = typer.Option(False, "--json", help="Print the result as JSON."),
) -> None:
    """Check the instance's client credentials live: the provider's token endpoint, with a code that cannot be
    valid. Nothing is created or sent on a user's behalf, and no secret is printed. Exit 1 when the provider
    refuses the credentials, 2 when the name is not an integration."""
    output.run("integrations check", json_output, lambda: _check_facts(name), _render_check, developer_redactor)

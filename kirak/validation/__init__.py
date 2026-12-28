# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
kirak.validation -- every problem in a project's config files, each with a stable code.

    validate_project(root, overrides=None, strict=False, env_names=None,
                     available_extras=None, only=None) -> List[Problem]

Structure (the packaged JSON Schemas) and meaning (references between files, providers,
installs). Startup runs the same checks (models, kirak.json, agent files) through the
loaders, so a project that validates never fails startup on its config files; validate
adds checks startup makes later or not at all, so it may report more.

overrides replaces files with unsaved drafts, checked together with the rest of the
project; nothing is written:
    "models"            the whole models config ({model name: config})
    "model:<name>"      one model (a file in models/)
    "manifest"          kirak.json
    "manifest_local"    kirak.local.json
    "agent:<name>"      agents/<name>.json
    "mcp:<name>"        mcp/<name>.json (an MCP server file)

Reads the project's files only: never its .env or the current directory, and never imports
its code.

    validate_code(root, overrides=None) -> (problems, not_checked)

`kirak validate --code`: hook registrations, imports and custom routes in the project's
Python files, read with `ast` (kirak/validation/code.py).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from kirak import schemas
from kirak.catalog.project import model_files, models_location
from kirak.core.builtin_models import TENANT_MODELS_FILE, builtin_models_files, tenant_models
from kirak.core.problems import Problem, error, warning

MANIFEST_FILE = "kirak.json"
LOCAL_FILE = "kirak.local.json"
MODELS_FILE = "models.json"
MODELS_DIR = "models"
AGENTS_DIR = "agents"
MCP_DIR = "mcp"
KINDS = ("models", "manifest", "agents", "mcp", "integrations")

INVALID_JSON = "invalid_json"
MANIFEST_MISSING = "manifest_missing"
MODEL_NAME_RESERVED = "model_name_reserved"
TABLE_RESERVED = "table_reserved"
UNKNOWN_OVERRIDE = "unknown_override"

_PACKAGE_DIR = Path(__file__).resolve().parents[1]


class _Files:
    """The project's config files as data, drafts applied."""

    def __init__(self, root: Path, overrides: Dict[str, Any]) -> None:
        self.root = root
        self.overrides = dict(overrides)
        self.problems: List[Problem] = []

    def _read(self, relative: str) -> Tuple[bool, Any]:
        path = self.root / relative
        if not path.is_file():
            return False, None
        try:
            return True, schemas.strip_schema_key(json.loads(path.read_text(encoding="utf-8-sig")))
        except ValueError as exc:
            self.problems.append(error(INVALID_JSON, f"{relative} is not valid JSON: {exc}", relative))
            return True, None

    def _draft(self, key: str) -> Tuple[bool, Any]:
        if key in self.overrides:
            return True, schemas.strip_schema_key(self.overrides.pop(key))
        return False, None

    def manifest(self) -> Optional[Dict[str, Any]]:
        from kirak.core.manifest import _merge_override

        found, base = self._draft("manifest")
        if not found:
            found, base = self._read(MANIFEST_FILE)
        if not found:
            self.problems.append(error(MANIFEST_MISSING, f"{MANIFEST_FILE} not found in {self.root}", MANIFEST_FILE))
            return None
        found_local, local = self._draft("manifest_local")
        if not found_local:
            found_local, local = self._read(LOCAL_FILE)
        if not isinstance(base, dict):
            return None
        merged = _merge_override(base, local) if isinstance(local, dict) else base
        # An integration's type may come from its profile; check_integrations reports a missing or wrong one.
        from kirak.integrations.profile_files import fill_instance_types

        return fill_instance_types(merged, self.root)[0]

    def models(self) -> Tuple[Dict[str, Any], Optional[Dict[str, str]]]:
        """(models, model name -> file) -- the file map is None for a models.json at the root.
        The models are where every tool reads them (catalog models_location)."""
        found, whole = self._draft("models")
        if found:
            return (whole if isinstance(whole, dict) else {}), None
        models_dir = self.root / MODELS_DIR
        if models_location(self.root) == models_dir:
            models, files = {}, {}
            for path in model_files(models_dir):
                relative = f"{MODELS_DIR}/{path.name}"
                _, data = self._read(relative)
                if data is not None:
                    models[path.stem], files[path.stem] = data, relative
            for key in [k for k in self.overrides if k.startswith("model:")]:
                name = key.split(":", 1)[1]
                models[name], files[name] = schemas.strip_schema_key(self.overrides.pop(key)), f"{MODELS_DIR}/{name}.json"
            return models, files
        location = models_location(self.root)
        relative = location.relative_to(self.root).as_posix() if location is not None else MODELS_FILE
        _, data = self._read(relative)
        models = data if isinstance(data, dict) else {}
        if relative == MODELS_FILE:
            return models, None
        return models, {name: relative for name in models}

    def agents(self) -> Dict[str, Any]:
        agents = {}
        agents_dir = self.root / AGENTS_DIR
        if agents_dir.is_dir():
            for path in sorted(agents_dir.glob("*.json")):
                relative = f"{AGENTS_DIR}/{path.name}"
                found, data = self._read(relative)
                if found and data is not None:
                    agents[relative] = data
        for key in [k for k in self.overrides if k.startswith("agent:")]:
            agents[f"{AGENTS_DIR}/{key.split(':', 1)[1]}.json"] = schemas.strip_schema_key(self.overrides.pop(key))
        return agents

    def mcp_servers(self) -> List[Tuple[str, Any]]:
        """(file, data) per MCP server file, read so a duplicate JSON key is an error."""
        from kirak.mcp.definitions import read_server_entries

        entries, problems = read_server_entries(self.root / MCP_DIR, self.root)
        self.problems.extend(problems)
        by_file = dict(entries)
        for key in [k for k in self.overrides if k.startswith("mcp:")]:
            by_file[f"{MCP_DIR}/{key.split(':', 1)[1]}.json"] = self.overrides.pop(key)
        return sorted(by_file.items())


def _builtin_model_configs(enabled_modules: Iterable[str], models: Any) -> Dict[str, Any]:
    configs: Dict[str, Any] = {}
    for source in builtin_models_files(enabled_modules):
        configs.update(json.loads((_PACKAGE_DIR / source).read_text(encoding="utf-8")))
    configs.update(_tenant_configs(models))
    return configs


def _tenant_configs(models: Any) -> Dict[str, Any]:
    """The membership table the runtime would build for these models (builtin_models.tenant_models)."""
    try:
        return tenant_models(models if isinstance(models, dict) else {})
    except ValueError:
        # Tenant columns of different types: tenant_type_mismatch reports it, and without one
        # type the table cannot be built, so validation goes on without it.
        return {}


def _reserved_tables(models: Dict[str, Any], builtin: Dict[str, Any], model_files) -> List[Problem]:
    """A model on a built-in model's table would read and write that table (users, auth_tokens, ...)
    under its own access rules. A model with a built-in model's name is reported separately."""
    tables = {config.get("table", name): name for name, config in builtin.items()}
    problems = []
    for name, config in models.items():
        table = config.get("table", name) if isinstance(config, dict) else None
        if name in builtin or table not in tables:
            continue
        problems.append(error(TABLE_RESERVED, (
            f"Model '{name}' uses the table '{table}' of the built-in model '{tables[table]}'. "
            f"Use a table of its own."
        ), (model_files or {}).get(name, MODELS_FILE), f"{name}.table"))
    return problems


def _builtin_models(enabled_modules: Iterable[str], models: Any) -> Dict[str, str]:
    """Built-in model name -> where it comes from, for the auth, core and enabled modules, and
    the membership table when the models are tenant-scoped."""
    names = {}
    for source in builtin_models_files(enabled_modules):
        for name in json.loads((_PACKAGE_DIR / source).read_text(encoding="utf-8")):
            names[name] = source
    for name in _tenant_configs(models):
        names[name] = TENANT_MODELS_FILE
    return names


def validate_project(
    root: Path,
    overrides: Optional[Dict[str, Any]] = None,
    strict: bool = False,
    env_names: Optional[Iterable[str]] = None,
    available_extras: Optional[Iterable[str]] = None,
    only: Optional[Iterable[str]] = None,
) -> List[Problem]:
    """Every problem in the project's config files, or only in the kinds `only` names (one kind or
    several, from KINDS).

    env_names: variable names the runtime will have; required ones missing are warnings
    (they may be set elsewhere), and the manifest's key checks (integrations keyring, storage
    signing key) look here instead of this process's environment. available_extras: pip extras of the runtime; None = this
    Python's packages. strict: models without an access block are errors (as strict_access).
    """
    from kirak.validation.agents import check_agents
    from kirak.validation.manifest import check_manifest
    from kirak.validation.mcp import check_mcp_servers
    from kirak.validation.models import check_models

    kinds = set(KINDS) if only is None else {only} if isinstance(only, str) else set(only)
    files = _Files(root, overrides or {})
    problems: List[Problem] = []

    manifest = files.manifest()
    manifest_data = manifest if isinstance(manifest, dict) else {}
    enabled = [str(m).lower().strip() for m in manifest_data.get("modules") or []]
    if "manifest" in kinds and manifest is not None:
        problems.extend(check_manifest(manifest, MANIFEST_FILE, extra=True, available_extras=available_extras,
                                       env_names=env_names))

    models: Dict[str, Any] = {}
    if kinds & {"models", "agents", "mcp"}:
        models, model_files = files.models()
    if "models" in kinds:
        builtin = _builtin_models(enabled, models)
        strict_access = strict or bool(manifest_data.get("strict_access"))
        problems.extend(check_models(models, strict_access, extra=True,
                                     known_models=_builtin_model_configs(enabled, models), files=model_files))
        for name in sorted(set(models) & set(builtin)):
            where = (model_files or {}).get(name, MODELS_FILE)
            problems.append(warning(MODEL_NAME_RESERVED, (
                f"Model '{name}' has the name of a built-in model ({builtin[name]}). Built-in models are "
                f"loaded after yours and silently override it, so this definition is ignored: built-in "
                f"models cannot be overridden or extended. Rename the model."
            ), where, name))
        problems.extend(_reserved_tables(models, _builtin_model_configs(enabled, models), model_files))

    if "agents" in kinds:
        all_models = {**_builtin_model_configs(enabled, models), **(models if isinstance(models, dict) else {})}
        problems.extend(check_agents(files.agents(), root, ai_enabled="ai" in enabled,
                                     models=all_models, modules=enabled,
                                     available_extras=available_extras,
                                     ai_config=manifest_data.get("ai") if isinstance(manifest_data.get("ai"), dict) else None))

    if "integrations" in kinds:
        from kirak.validation.integrations import check_integrations
        problems.extend(check_integrations(root, manifest_data, enabled))

    if "mcp" in kinds:
        # The app's models as the runtime has them: the project's over the built-in ones.
        all_models = {**_builtin_model_configs(enabled, models), **(models if isinstance(models, dict) else {})}
        problems.extend(check_mcp_servers(files.mcp_servers(), all_models, enabled))

    if only is None and env_names is not None and manifest is not None:
        from kirak.catalog.env import env_requirements
        _, env_problems = env_requirements(root, env_names)
        problems.extend(warning(p.code, p.message, p.file, p.path) for p in env_problems)

    for key in files.overrides:
        problems.append(error(UNKNOWN_OVERRIDE, (
            f"Unknown override '{key}'. Use models, model:<name>, manifest, manifest_local, agent:<name> or mcp:<name>."
        )))
    return files.problems + problems


def validate_code(root: Path, overrides: Optional[Dict[str, Any]] = None) -> Tuple[List[Problem], List[Dict[str, Any]]]:
    """(problems, not_checked) in the project's Python files, checked against its kirak.json and
    models (drafts applied). Problems reading those files are validate_project's to report."""
    from kirak.validation.code import check_code

    files = _Files(root, dict(overrides or {}))
    manifest = files.manifest() or {}
    enabled = [str(m).lower().strip() for m in manifest.get("modules") or []]
    models, _ = files.models()
    model_names = set(models if isinstance(models, dict) else {}) | set(_builtin_models(enabled, models))
    return check_code(root, manifest, model_names, enabled)


def mcp_project_files(root: Path) -> Tuple[Dict[str, Any], Dict[str, Any], List[Tuple[str, Any]], List[Problem]]:
    """(manifest, models, mcp/ entries, problems reading them): what `kirak validate mcp` checks
    the server files against -- the models as the runtime has them, the project's over the
    built-in ones. For `kirak mcp inspect`."""
    files = _Files(root, {})
    manifest = files.manifest() or {}
    enabled = [str(m).lower().strip() for m in manifest.get("modules") or []]
    models, _ = files.models()
    all_models = {**_builtin_model_configs(enabled, models), **(models if isinstance(models, dict) else {})}
    entries = files.mcp_servers()
    return manifest, all_models, entries, files.problems


__all__ = ["validate_project", "validate_code", "mcp_project_files", "KINDS"]

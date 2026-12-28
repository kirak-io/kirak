# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The public catalog functions (re-exported by kirak.catalog)."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set

from kirak.catalog import assemble, specs
from kirak.catalog.types import ModuleSpec, ProviderKindSpec
from kirak.core.problems import Problem, UsageError
from kirak.catalog.project import _read_json, read_manifest


def _extras(available_extras: Optional[Iterable[str]]) -> Optional[Set[str]]:
    return assemble.covered_extras(available_extras) if available_extras is not None else None


def _at_path(manifest: Dict[str, Any], dotted: str) -> Dict[str, Any]:
    node: Any = manifest
    for key in dotted.split("."):
        node = node.get(key) if isinstance(node, dict) else None
    return node if isinstance(node, dict) else {}


def _configured(manifest: Dict[str, Any], kind: ProviderKindSpec) -> Dict[str, Any]:
    provider_set = _at_path(manifest, kind.manifest_path)
    instances = provider_set.get("providers")
    instances = instances if isinstance(instances, dict) else {}
    builtin_types = {p.type for p in kind.providers}
    return {
        "default_provider": provider_set.get("default_provider"),
        "instances": [
            {
                "name": name,
                "type": cfg.get("type") if isinstance(cfg, dict) else None,
                "builtin": isinstance(cfg, dict) and cfg.get("type") in builtin_types,
            }
            for name, cfg in instances.items()
        ],
    }


class _Project:
    """What one project enables and configures, read from kirak.json (+ kirak.local.json)."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.problems: List[Problem] = []
        self.manifest = read_manifest(root, self.problems)
        listed = self.manifest.get("modules")
        self.enabled = set(listed) if isinstance(listed, list) else set()

    def is_enabled(self, module: ModuleSpec) -> bool:
        return module.always_enabled or module.name in self.enabled

    def required_extras(self) -> Set[str]:
        from kirak.catalog.specs.core import DATABASE_DRIVERS, DEFAULT_DATABASE_TYPE

        database = self.manifest.get("database")
        db_type = (database.get("type") if isinstance(database, dict) else None) or DEFAULT_DATABASE_TYPE
        driver = DATABASE_DRIVERS.get(str(db_type).lower())
        extras = {driver[0]} if driver and driver[0] else set()
        for module in specs.MODULES:
            if not self.is_enabled(module):
                continue
            if module.pip_extra:
                extras.add(module.pip_extra)
            for kind in module.provider_kinds:
                types = {instance["type"] for instance in _configured(self.manifest, kind)["instances"]}
                extras.update(p.pip_extra for p in kind.providers if p.type in types and p.pip_extra)
            if module.name == "ai":
                extras.update(self._agent_model_extras())
        return extras

    def _agent_model_extras(self) -> Set[str]:
        from kirak.catalog.specs.ai import MODEL_PROVIDERS

        by_prefix = {prefix: p for p in MODEL_PROVIDERS for prefix in p.prefixes}
        extras: Set[str] = set()
        for path in sorted((self.root / "agents").glob("*.json")):
            agent = _read_json(self.root, path, self.problems)
            if not isinstance(agent, dict):
                continue
            for key in ("model", "fallback_model", "reviewer_model"):
                model = agent.get(key)
                provider = by_prefix.get(model.split(":", 1)[0]) if isinstance(model, str) and ":" in model else None
                if provider and provider.pip_extra:
                    extras.add(provider.pip_extra)
        return extras

    def overlay_module(self, module: ModuleSpec, data: Dict[str, Any]) -> Dict[str, Any]:
        data["enabled"] = self.is_enabled(module)
        kinds = {k.name: k for k in module.provider_kinds}
        for kind_data in data.get("provider_kinds", []):
            if isinstance(kind_data, dict):
                kind_data["configured"] = _configured(self.manifest, kinds[kind_data["name"]])
        return data


def _project(root: Optional[Path]) -> Optional[_Project]:
    return _Project(root) if root is not None else None


def installed_catalog(available_extras: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """Everything this Kirak version knows: modules, providers (built-in, whether installed or
    not, and third-party from entry points), core facts, social and AI model providers.

    available_extras: pip extras the target runtime has; None = what this Python can import.
    """
    return assemble.installed_catalog(available_extras)


def project_catalog(root: Path, available_extras: Optional[Iterable[str]] = None,
                    env_names: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """installed_catalog() plus, for one project, which modules are enabled, which provider
    instances kirak.json configures and the environment variables it needs (with env_names,
    whether each is set). Reads the project's files only; never a variable's value."""
    from kirak.catalog.env import env_requirements

    catalog = assemble.installed_catalog(available_extras)
    project = _Project(root)
    for spec, data in zip(specs.MODULES, catalog["modules"]):
        project.overlay_module(spec, data)
    variables, env_problems = env_requirements(root, env_names)
    catalog["project"] = {
        "root": str(root),
        "enabled_modules": sorted(m.name for m in specs.MODULES if project.is_enabled(m)),
        "required_extras": sorted(project.required_extras()),
        "env": variables,
        "problems": [p.to_dict() for p in project.problems + env_problems],
    }
    return catalog


def required_extras(root: Path) -> List[str]:
    """The pip extras a runtime needs to run this project, and no more: the driver of its
    database.type, each enabled module's and those of the provider instances it configures,
    and with ai enabled, those of the model providers its agents/*.json name."""
    return sorted(_Project(root).required_extras())


def modules(root: Optional[Path] = None, available_extras: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
    """One summary per module; with a project root, also whether the project enables it."""
    extras, project = _extras(available_extras), _project(root)
    result = []
    for spec in specs.MODULES:
        data = assemble.module_summary(spec, extras)
        if project is not None:
            data["enabled"] = project.is_enabled(spec)
        result.append(data)
    return result


def module(name: str, root: Optional[Path] = None, available_extras: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """Everything about one module. Raises UsageError for an unknown name."""
    spec = assemble.find_module(name)
    data = assemble.module_detail(spec, _extras(available_extras))
    project = _project(root)
    return project.overlay_module(spec, data) if project is not None else data


def providers(module_name: str, kind: Optional[str] = None, root: Optional[Path] = None,
              available_extras: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
    """Every provider of a module (or of one of its kinds), in full."""
    spec = assemble.find_module(module_name)
    extras = _extras(available_extras)
    result = []
    for kind_spec in assemble.find_kind(spec, kind):
        result.extend(assemble.kind_providers(spec, kind_spec, extras))
    project = _project(root)
    if project is not None:
        for data in result:
            configured = _configured(project.manifest, _kind_by_name(spec, data["kind"]))
            data["configured_instances"] = [i["name"] for i in configured["instances"] if i["type"] == data["type"]]
    return result


def provider(module_name: str, provider_type: str, kind: Optional[str] = None, root: Optional[Path] = None,
             available_extras: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """One provider type. Raises UsageError for an unknown module, kind or type, or when the
    type exists in several kinds of the module and no kind is given."""
    matches = [p for p in providers(module_name, kind, root, available_extras) if p["type"] == provider_type]
    if not matches:
        raise UsageError(assemble.UNKNOWN_PROVIDER, f"Module '{module_name}' has no provider '{provider_type}'.")
    if len(matches) > 1:
        kinds = ", ".join(p["kind"] for p in matches)
        raise UsageError(assemble.UNKNOWN_PROVIDER_KIND,
                         f"Provider '{provider_type}' exists in several kinds of '{module_name}' ({kinds}); pass --kind.")
    return matches[0]


def _kind_by_name(spec: ModuleSpec, name: str) -> ProviderKindSpec:
    return next(k for k in spec.provider_kinds if k.name == name)

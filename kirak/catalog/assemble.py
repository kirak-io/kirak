# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Builds the catalog -- plain JSON-serializable data -- from the specs in
kirak/catalog/specs, the packaged schemas, the bundled model files and the
provider entry points of installed third-party packages.

Internal to Kirak: not part of the public API (docs/reference/api-stability.md),
so it may change in any release.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from importlib import metadata as importlib_metadata
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set

from kirak import schemas
from kirak.__version__ import __version__
from kirak.catalog import specs
from kirak.catalog.specs import ai as ai_specs
from kirak.catalog.specs import auth as auth_specs
from kirak.catalog.specs import core as core_specs
from kirak.core.module_check import module_exists
from kirak.catalog.types import ModuleSpec, OperationSpec, ParamSpec, ProviderKindSpec, ProviderSpec
from kirak.core.problems import UsageError

# 2: a module's "operations" became objects with typed params (was a list of names).
CATALOG_FORMAT = 2

UNKNOWN_MODULE = "unknown_module"
UNKNOWN_PROVIDER = "unknown_provider"
UNKNOWN_PROVIDER_KIND = "unknown_provider_kind"

_PACKAGE_DIR = Path(__file__).resolve().parents[1]
_DISTRIBUTION = "kirak"
_REQUIREMENT_NAME = re.compile(r"^\s*([A-Za-z0-9._-]+)\s*(?:\[([^\]]*)\])?")
_EXTRA_MARKER = re.compile(r"""extra\s*==\s*["']([^"']+)["']""")


# ---------------------------------------------------------------------------
# Installed or not
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def _extra_packages() -> Dict[str, frozenset]:
    """pip extra -> the packages it installs, from kirak's own package metadata. A package
    with extras also counts as "package[extra]" for each, so ai-openai
    (pydantic-ai-slim[openai]) does not cover ai-anthropic (pydantic-ai-slim[anthropic])."""
    packages: Dict[str, Set[str]] = {}
    try:
        requirements = importlib_metadata.requires(_DISTRIBUTION) or []
    except importlib_metadata.PackageNotFoundError:
        return {}
    for requirement in requirements:
        extra = _EXTRA_MARKER.search(requirement)
        name = _REQUIREMENT_NAME.match(requirement)
        if extra and name:
            package = name.group(1).lower().replace("_", "-")
            items = packages.setdefault(extra.group(1), set())
            items.add(package)
            items.update(f"{package}[{e.strip().lower()}]" for e in (name.group(2) or "").split(",") if e.strip())
    return {extra: frozenset(names) for extra, names in packages.items()}


def covered_extras(available: Iterable[str]) -> Set[str]:
    """Every extra whose packages the `available` extras install (all-payments covers payments-razorpay)."""
    by_extra = _extra_packages()
    available = set(available)
    installed_packages: Set[str] = set()
    for extra in available:
        installed_packages |= by_extra.get(extra, frozenset())
    covered = set(available)
    for extra, packages in by_extra.items():
        if packages <= installed_packages:
            covered.add(extra)
    return covered


def _importable(name: str) -> bool:
    try:
        return module_exists(name)
    except (ImportError, ValueError):
        return False  # a parent package of a dotted name is missing


def is_installed(pip_extra: Optional[str], install_check: Optional[str], extras: Optional[Set[str]]) -> bool:
    if pip_extra is None:
        return True
    if extras is not None:
        return pip_extra in extras
    return install_check is None or _importable(install_check)


def install_hint(pip_extra: Optional[str]) -> Optional[str]:
    return f'pip install "kirak[{pip_extra}]"' if pip_extra else None


# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------

def _secret_env_var(kind: ProviderKindSpec, name: str) -> str:
    return f"{kind.env_prefix}_<INSTANCE>_{name.upper()}"


def _example_block(kind: ProviderKindSpec, spec: ProviderSpec) -> Dict[str, Any]:
    """A kirak.json fragment enabling one instance of the provider, named after its type."""
    instance: Dict[str, Any] = {"type": spec.type}
    for setting in spec.settings:
        if setting.required:
            instance[setting.name] = f"<{setting.name}>"
    provider_set = {"default_provider": spec.type, "providers": {spec.type: instance}}
    node: Dict[str, Any] = provider_set
    for key in reversed(kind.manifest_path.split(".")):
        node = {key: node}
    return node


def _builtin_provider(module: ModuleSpec, kind: ProviderKindSpec, spec: ProviderSpec,
                      extras: Optional[Set[str]]) -> Dict[str, Any]:
    return {
        "type": spec.type,
        "module": module.name,
        "kind": kind.name,
        "source": "builtin",
        "summary": spec.summary,
        "website": spec.website,
        "class_path": spec.class_path,
        "pip_extra": spec.pip_extra,
        "installed": is_installed(spec.pip_extra, spec.install_check, extras),
        "install_hint": install_hint(spec.pip_extra),
        "capabilities": list(spec.capabilities),
        "verifies": spec.verifies or None,
        "workers": {"supported": not spec.workers, "reason": spec.workers or None},
        "settings": [
            {"name": s.name, "type": s.type, "description": s.description,
             "default": s.default, "required": s.required}
            for s in spec.settings
        ],
        "secrets": [
            {"name": s.name, "description": s.description, "required": s.required,
             "env_var": _secret_env_var(kind, s.name)}
            for s in spec.secrets
        ],
        "example": _example_block(kind, spec),
    }


@lru_cache(maxsize=1)
def _all_entry_points() -> Any:
    """Every installed package's entry points, read once per process: each read goes through
    the metadata of every installed package, and the catalog asks for about 11 groups."""
    return importlib_metadata.entry_points()


def entry_points(group: str) -> List[Any]:
    eps = _all_entry_points()
    if hasattr(eps, "select"):
        return list(eps.select(group=group))
    return list(eps.get(group, []))  # Python 3.9 returns a dict


def _third_party_provider(module: ModuleSpec, kind: ProviderKindSpec, entry_point: Any) -> Dict[str, Any]:
    """A provider type added by an installed package. Installed by definition, so its class
    is read directly; it has no spec, so settings are unknown."""
    data: Dict[str, Any] = {
        "type": entry_point.name,
        "module": module.name,
        "kind": kind.name,
        "source": "entry_point",
        "summary": "",
        "website": None,
        "class_path": entry_point.value,
        "pip_extra": None,
        "installed": True,
        "install_hint": None,
        "capabilities": [],
        "verifies": None,
        "settings": [],
        "secrets": [],
        "example": None,
    }
    try:
        cls = entry_point.load()
    except Exception as exc:  # reported, not raised: one broken package must not hide the rest
        data["installed"] = False
        data["load_error"] = f"{type(exc).__name__}: {exc}"
        return data
    doc = (cls.__doc__ or "").strip()
    data["summary"] = doc.splitlines()[0] if doc else ""
    data["website"] = getattr(cls, "WEBSITE", None) or None
    data["capabilities"] = sorted(c.__name__ for c in cls.__mro__ if c.__name__.startswith("Supports"))
    data["secrets"] = [
        {"name": name, "description": "", "required": True, "env_var": _secret_env_var(kind, name)}
        for name in getattr(cls, "SECRET_FIELDS", ())
    ]
    return data


def kind_providers(module: ModuleSpec, kind: ProviderKindSpec, extras: Optional[Set[str]]) -> List[Dict[str, Any]]:
    providers = [_builtin_provider(module, kind, spec, extras) for spec in kind.providers]
    builtin_types = {spec.type for spec in kind.providers}
    for entry_point in entry_points(kind.entry_point_group):
        if entry_point.name not in builtin_types:
            providers.append(_third_party_provider(module, kind, entry_point))
    return providers


# ---------------------------------------------------------------------------
# Modules
# ---------------------------------------------------------------------------

def _inline_refs(node: Any, definitions: Dict[str, Any]) -> Any:
    """Resolve "#/definitions/..." references so a schema section stands on its own."""
    if isinstance(node, dict):
        wrapped = node.get("allOf")
        if isinstance(wrapped, list) and len(wrapped) == 1 and isinstance(wrapped[0], dict) and "$ref" in wrapped[0]:
            # Draft-07 ignores keywords next to $ref, so the schemas write {"allOf": [{"$ref": ...}], "description": ...}
            node = {**{k: v for k, v in node.items() if k != "allOf"}, **wrapped[0]}
        ref = node.get("$ref", "")
        if ref.startswith("#/definitions/"):
            target = dict(definitions[ref.rsplit("/", 1)[-1]])
            extra = {k: v for k, v in node.items() if k != "$ref"}
            return _inline_refs({**target, **extra}, definitions)
        return {k: _inline_refs(v, definitions) for k, v in node.items()}
    if isinstance(node, list):
        return [_inline_refs(v, definitions) for v in node]
    return node


def _settings_schema(module: ModuleSpec) -> Optional[Dict[str, Any]]:
    if not module.manifest_section:
        return None
    manifest = schemas.load_schema("manifest")
    section = manifest["properties"].get(module.manifest_section)
    return _inline_refs(section, manifest.get("definitions", {})) if section else None


def _internal_models(module: ModuleSpec) -> List[str]:
    if not module.models_file:
        return []
    models = json.loads((_PACKAGE_DIR / module.models_file).read_text(encoding="utf-8"))
    return sorted(models)


def _param_schema(param: ParamSpec) -> Dict[str, Any]:
    schema: Dict[str, Any] = {"type": [param.type, "boolean"] if param.or_boolean else param.type,
                              "description": param.description}
    if param.enum:
        schema["enum"] = list(param.enum)
    if param.format:
        schema["format"] = param.format
    if param.items:
        schema["items"] = {"type": param.items}
    if param.default is not None:
        schema["default"] = param.default
    if param.providers:
        schema["x-kirak-providers"] = list(param.providers)
    return schema


def params_schema(operation: OperationSpec, exclude: Iterable[str] = ()) -> Dict[str, Any]:
    """The operation's params dict as a JSON Schema object, without the `exclude` params. A
    property only some provider types read lists them in "x-kirak-providers"."""
    params = [param for param in operation.params if param.name not in set(exclude)]
    schema: Dict[str, Any] = {
        "type": "object",
        "properties": {param.name: _param_schema(param) for param in params},
    }
    required = [param.name for param in params if param.required]
    if required:
        schema["required"] = required
    return schema


def operation_providers(module: ModuleSpec, operation: OperationSpec) -> Optional[List[str]]:
    """The built-in provider types that support the operation, or None when every one does."""
    if operation.providers:
        return list(operation.providers)
    if not operation.capability:
        return None
    return [
        spec.type for kind in module.provider_kinds for spec in kind.providers
        if operation.capability in spec.capabilities
    ]


def _operation(module: ModuleSpec, operation: OperationSpec) -> Dict[str, Any]:
    return {
        "name": operation.name,
        "description": operation.description,
        "effect": operation.effect,
        "tool_safe": operation.tool_safe,
        "additional_params": operation.additional_params,
        "providers": operation_providers(module, operation),
        "params": params_schema(operation),
        "result": operation.result,
    }


def _hook_events(module: ModuleSpec) -> List[Dict[str, str]]:
    events = []
    for operation in (op.name for op in module.operations):
        events.append({
            "name": f"before_{operation}",
            "fires": f"before {operation} runs",
            "receives": f"the {operation} parameters; the returned value is what {operation} receives",
        })
        events.append({
            "name": f"after_{operation}",
            "fires": f"after {operation} succeeded",
            "receives": "the result envelope; the returned value is what the caller receives",
        })
    for event in module.extra_hook_events:
        events.append({"name": event.name, "fires": event.fires, "receives": event.receives})
    return events


def _provider_counts(module: ModuleSpec, extras: Optional[Set[str]]) -> tuple:
    total = sum(len(kind.providers) for kind in module.provider_kinds)
    installed_count = sum(
        1 for kind in module.provider_kinds for spec in kind.providers
        if is_installed(spec.pip_extra, spec.install_check, extras)
    )
    return installed_count, total


def module_summary(module: ModuleSpec, extras: Optional[Set[str]]) -> Dict[str, Any]:
    providers_installed, providers_total = _provider_counts(module, extras)
    return {
        "name": module.name,
        "summary": module.summary,
        "always_enabled": module.always_enabled,
        "pip_extra": module.pip_extra,
        "installed": is_installed(module.pip_extra, module.install_check, extras),
        "install_hint": install_hint(module.pip_extra),
        "provider_kinds": [kind.name for kind in module.provider_kinds],
        "providers_installed": providers_installed,
        "providers_total": providers_total,
    }


def module_detail(module: ModuleSpec, extras: Optional[Set[str]]) -> Dict[str, Any]:
    data = module_summary(module, extras)
    data.update({
        "manifest_section": module.manifest_section,
        "settings_schema": _settings_schema(module),
        "internal_models": _internal_models(module),
        "hook_model": module.hook_model,
        "operations": [_operation(module, op) for op in module.operations],
        "hook_events": _hook_events(module),
        "api_notes": list(module.api_notes),
        "error_codes": [
            {"code": e.code, "status": e.status, "meaning": e.meaning} for e in module.error_codes
        ],
        "system_api": module.system_api,
        "provider_kinds": [
            {
                "name": kind.name,
                "manifest_path": kind.manifest_path,
                "env_prefix": kind.env_prefix,
                "entry_point_group": kind.entry_point_group,
                "providers": kind_providers(module, kind, extras),
            }
            for kind in module.provider_kinds
        ],
    })
    return data


def find_module(name: str) -> ModuleSpec:
    module = specs.MODULES_BY_NAME.get(name)
    if module is None:
        known = ", ".join(sorted(specs.MODULES_BY_NAME))
        raise UsageError(UNKNOWN_MODULE, f"Unknown module '{name}'. Modules: {known}")
    return module


def find_operation(ref: str) -> Optional[OperationSpec]:
    """The operation "<module>.<name>" refers to, or None."""
    module_name, _, name = ref.partition(".")
    module = specs.MODULES_BY_NAME.get(module_name)
    if module is None:
        return None
    return next((op for op in module.operations if op.name == name), None)


def find_kind(module: ModuleSpec, kind: Optional[str]) -> List[ProviderKindSpec]:
    """The module's provider sets, or the one named `kind`."""
    if not module.provider_kinds:
        raise UsageError(UNKNOWN_PROVIDER_KIND, f"Module '{module.name}' has no providers.")
    if kind is None:
        return list(module.provider_kinds)
    for candidate in module.provider_kinds:
        if candidate.name == kind:
            return [candidate]
    names = ", ".join(k.name for k in module.provider_kinds if k.name) or "(none)"
    raise UsageError(UNKNOWN_PROVIDER_KIND, f"Module '{module.name}' has no provider kind '{kind}'. Kinds: {names}")


# ---------------------------------------------------------------------------
# Core, social providers, AI model providers
# ---------------------------------------------------------------------------

def core_facts() -> Dict[str, Any]:
    field = schemas.load_schema("model")["definitions"]["field"]
    return {
        "crud_operations": list(core_specs.CRUD_OPERATIONS),
        "crud_hook_events": [f"{when}_{op}" for op in core_specs.CRUD_OPERATIONS for when in ("before", "after")],
        "field_types": list(field["properties"]["type"]["enum"]),
        "field_properties": {
            name: prop.get("description", "") for name, prop in field["properties"].items()
        },
        "lifecycle_callbacks": [
            {"name": c.name, "signature": c.signature, "fires": c.fires, "passed_to": c.passed_to}
            for c in core_specs.LIFECYCLE_CALLBACKS
        ],
    }


_PROTOCOL_LABELS = {
    "oauth2": "OAuth 2.0",
    "oauth1": "OAuth 1.0a",
    "openid_connect": "OpenID Connect",
    "openid": "OpenID 2.0",
    "saml": "SAML 2.0",
    "other": "its own protocol",
}
_PROTOCOL_TOKENS = {"oauth", "oauth1", "oauth2", "openid", "openidconnect", "oidc"}


def _derived_display_name(name: str) -> str:
    """"yandex-oauth2" -> "Yandex"; used for backends without a hand-written name."""
    tokens = [t for t in re.split(r"[-_]", name) if t and t.lower() not in _PROTOCOL_TOKENS]
    return " ".join(t[:1].upper() + t[1:] for t in tokens) or name


def social_providers() -> List[Dict[str, Any]]:
    """Every social login backend installed with kirak (social-core's and Kirak's own),
    read from the installed packages: how to enable it in kirak.json, its secret, and the
    extra social-core settings its code reads."""
    from kirak.auth.social.credentials import secret_variable
    from kirak.auth.social.discovery import social_backends
    from kirak.auth.social.settings import _MANIFEST_MAP, REQUIRED_BACKEND_SETTINGS, backend_manifest_settings, setting_prefix

    providers = []
    for name, backend in social_backends().items():
        block = name
        prefix = setting_prefix(name)
        display = auth_specs.SOCIAL_DISPLAY_NAMES.get(name) or _derived_display_name(name)
        keys, secret_settings = backend_manifest_settings(backend)
        key_of = {setting: key for key, setting in keys.items()}
        extra_settings = []
        required = REQUIRED_BACKEND_SETTINGS.get(name, ())
        for setting in dict.fromkeys((*backend.settings_read, *required)):
            location = _MANIFEST_MAP.get(prefix + setting)
            if location:
                kirak_key = f"auth.social.{location[0]}.{location[1]}"
            elif setting in key_of:
                kirak_key = f"auth.social.{block}.{key_of[setting]}"
            else:
                kirak_key = None
            extra_settings.append({
                "name": setting,
                "social_core_setting": prefix + setting,
                # The backend reads it with a default, so leaving it unset is fine.
                "has_default": setting in backend.settings_with_default,
                # Startup and `kirak validate` refuse the provider while it is unset.
                "required": setting in required,
                # Where it is set: a kirak.json key, or (a secret) an environment variable.
                "kirak_key": kirak_key,
                "env_var": prefix + setting if setting in secret_settings else None,
            })
        providers.append({
            "name": name,
            "display_name": display,
            "website": auth_specs.SOCIAL_WEBSITES.get(name),
            "description": f"Sign in with {display} over {_PROTOCOL_LABELS[backend.protocol]}.",
            "protocol": backend.protocol,
            "pkce": backend.pkce,
            "redirect_flow": backend.redirect_flow,
            "source": backend.source,
            "class_path": backend.class_path,
            "installed": not backend.missing_packages,
            "missing_packages": list(backend.missing_packages),
            "install_hint": backend.install_hint,
            "requires_install": backend.requires_install,
            "settings_block": f"auth.social.{block}",
            "settings": list(auth_specs.social_settings(block, backend.protocol)),
            "secret_env_var": secret_variable(backend),
            "extra_settings": extra_settings,
        })
    return providers


def ai_model_providers(extras: Optional[Set[str]]) -> List[Dict[str, Any]]:
    return [
        {
            "name": p.name,
            "prefixes": list(p.prefixes),
            "pip_extra": p.pip_extra,
            "installed": is_installed(p.pip_extra, p.install_check, extras),
            "install_hint": install_hint(p.pip_extra),
            "api_key_env": list(p.api_key_env),
            "website": p.website,
        }
        for p in ai_specs.MODEL_PROVIDERS
    ]


def integration_profiles() -> List[Dict[str, Any]]:
    """The bundled integration profiles: what each service needs, its scopes and what they mean, its settings,
    notes and examples. A project's own profiles are listed by `kirak validate`, not here."""
    from kirak.integrations.profile_files import packaged_profiles
    listed = []
    for name, profile in sorted(packaged_profiles().items()):
        scopes = profile.get("scopes") or {}
        listed.append({
            "name": name,
            "title": profile["title"],
            "website": profile.get("website"),
            "docs_url": profile["docs_url"],
            "api_spec": profile.get("api_spec"),
            "auth": profile["auth"]["type"],
            "scopes": {"default": scopes.get("default", []), "offline": scopes.get("offline"),
                       "known": scopes.get("known", {})},
            "settings": profile.get("settings", {}),
            "secrets": profile["secrets"],
            "connect": profile.get("connect", {}),
            "notes": profile.get("notes", []),
            "examples": profile.get("examples", []),
            "verify": profile.get("verify"),
        })
    return listed


def installed_catalog(available_extras: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    extras = covered_extras(available_extras) if available_extras is not None else None
    return {
        "catalog_format": CATALOG_FORMAT,
        "kirak_version": __version__,
        "modules": [module_detail(m, extras) for m in specs.MODULES],
        "core": core_facts(),
        "social_providers": social_providers(),
        "integration_profiles": integration_profiles(),
        "ai_model_providers": ai_model_providers(extras),
        "schemas": list(schemas.SCHEMA_NAMES),
    }

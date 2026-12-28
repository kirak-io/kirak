# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
The environment variables one project needs, from its kirak.json and agent files.

    env_requirements(root, env_names=None) -> (variables, problems)

Every variable Kirak reads is declared: core and module ones as EnvVarSpecs in
kirak/catalog/specs, provider secrets as ProviderSpec.secrets (one variable per
configured instance), social login secrets by the auth module's own map, AI model keys
by the model providers the project's agents use. A test fails when the code reads an
environment variable that is not declared.

Only variable NAMES go in and out: `env_names` says which are set (the CLI passes the
names from the process environment and the project's .env, Kirak Studio the names it
stores), and nothing here reads a value. development_value() makes one, in the format
Core accepts at startup, for `kirak new` and for building an app that is never run.
"""
from __future__ import annotations

import base64
import importlib
import json
import secrets as _secrets
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from kirak.catalog import assemble, specs
from kirak.catalog.specs import ai as ai_specs
from kirak.catalog.specs import core as core_specs
from kirak.catalog.types import FERNET, HEX, KEYRING, EnvVarSpec, ProviderKindSpec, ProviderSpec, SecretSpec
from kirak.core.problems import Problem, error
from kirak.catalog.project import AGENTS_DIR, read_manifest

ENV_MISSING = "env_missing"

CORE = "core"


def _variable(name: str, purpose: str, required: bool, secret: bool, needed_by: str,
              alternatives: Tuple[str, ...] = (), default: Optional[str] = None,
              label: Optional[str] = None, where: Optional[str] = None, format: str = HEX) -> Dict[str, Any]:
    """One variable. label and where come from an integration profile: the service's own name for the secret, and
    where to get it."""
    return {
        "name": name,
        "purpose": purpose,
        "required": required,
        "secret": secret,
        "needed_by": needed_by,
        "alternatives": list(alternatives),
        "default": default,
        "label": label,
        "where": where,
        "format": format,
    }


def development_value(variable: Dict[str, Any]) -> str:
    """A fresh random value for variable, in its format: what `kirak new` writes to .env and what building an app
    that is never run sets for a missing required secret."""
    raw = _secrets.token_bytes(32)
    if variable.get("format") == FERNET:
        return base64.urlsafe_b64encode(raw).decode()
    if variable.get("format") == KEYRING:
        return base64.b64encode(raw).decode()
    return raw.hex()


def _missing_text(variable: Dict[str, Any]) -> str:
    text = f"{variable['name']} is not set ({variable['purpose']})"
    if variable["where"]:
        # No colon after the label: the output redactor reads "<...secret>: value" as a secret and masks it.
        text += f". The service calls it {variable['label']}; find it at {variable['where']}"
    return text


def _setting(manifest: Dict[str, Any], path: str) -> Any:
    node: Any = manifest
    for key in path.split("."):
        node = node.get(key) if isinstance(node, dict) else None
    return node


def _declared(spec: EnvVarSpec, needed_by: str, manifest: Dict[str, Any]) -> Dict[str, Any]:
    required = spec.required
    if spec.required_when is not None:
        path, value = spec.required_when
        required = required or _setting(manifest, path) == value
    return _variable(spec.name, spec.purpose, required, spec.secret, needed_by, default=spec.default,
                     format=spec.format)


def instance_secrets(spec: ProviderSpec, root: Path, cfg: Dict[str, Any]) -> Tuple[SecretSpec, ...]:
    """The secrets one configured instance of spec reads."""
    if spec.instance_secrets is None:
        return spec.secrets
    module_path, _, function = spec.instance_secrets.partition(":")
    return getattr(importlib.import_module(module_path), function)(root, cfg)


def _provider_variables(root: Path, kind: ProviderKindSpec, manifest: Dict[str, Any]) -> List[Dict[str, Any]]:
    """One variable per secret of every configured instance: <PREFIX>_<INSTANCE>_<FIELD>."""
    node = _setting(manifest, kind.manifest_path)
    instances = node.get("providers") if isinstance(node, dict) else None
    if not isinstance(instances, dict):
        return []
    by_type = {p.type: p for p in kind.providers}
    variables = []
    for instance, cfg in instances.items():
        provider_type = cfg.get("type") if isinstance(cfg, dict) else None
        spec = by_type.get(provider_type)
        secrets = instance_secrets(spec, root, cfg) if spec else ()
        where = f"{kind.manifest_path}.providers.{instance} ({provider_type})"
        for secret in secrets:
            variables.append(_variable(
                f"{kind.env_prefix}_{instance}_{secret.name}".upper(),
                secret.description, secret.required, True, where, label=secret.label, where=secret.where,
            ))
        if spec is None:
            variables.extend(_third_party_secrets(kind, instance, provider_type, where))
    return variables


def _third_party_secrets(kind: ProviderKindSpec, instance: str, provider_type: Any, where: str) -> List[Dict[str, Any]]:
    for entry_point in assemble.entry_points(kind.entry_point_group):
        if entry_point.name != provider_type:
            continue
        try:
            fields = getattr(entry_point.load(), "SECRET_FIELDS", ())
        except Exception:  # an unloadable provider is reported by validation, not here
            return []
        return [
            _variable(f"{kind.env_prefix}_{instance}_{field}".upper(), f"Secret '{field}' of the provider.",
                      True, True, where)
            for field in fields
        ]
    return []


def _social_variables(manifest: Dict[str, Any]) -> List[Dict[str, Any]]:
    enabled = (manifest.get("auth") or {}).get("social_providers") or []
    if not enabled or not isinstance(enabled, list):
        return []
    by_name = {p["name"].lower(): p for p in assemble.social_providers()}
    variables = []
    for name in enabled:
        provider = by_name.get(str(name).strip().lower())
        if provider is None:
            continue  # an unknown name is reported by validation
        # The auth module also accepts social-core's own SOCIAL_AUTH_<NAME>_SECRET.
        generic = f"SOCIAL_AUTH_{provider['name'].upper().replace('-', '_')}_SECRET"
        alternatives = (generic,) if generic != provider["secret_env_var"] else ()
        variables.append(_variable(
            provider["secret_env_var"], f"Client secret of the {provider['display_name']} login.",
            True, True, f"auth.social_providers ({provider['name']})", alternatives=alternatives,
        ))
        # Other secret settings the backend reads (Azure's CLIENT_ASSERTION, SAML's SP_PRIVATE_KEY,
        # ...). Whether one is needed depends on the provider's setup, so none is required.
        for setting in provider["extra_settings"]:
            if setting["env_var"] and setting["env_var"] != generic:
                variables.append(_variable(
                    setting["env_var"], f"{setting['name']} setting of the {provider['display_name']} login.",
                    False, True, f"auth.social_providers ({provider['name']})",
                ))
    return variables


def _agent_models(root: Path) -> Set[str]:
    models = set()
    agents_dir = root / AGENTS_DIR
    if not agents_dir.is_dir():
        return models
    for path in agents_dir.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue  # reported by `kirak info` / validation
        if isinstance(data, dict):
            models |= {data[k] for k in ("model", "fallback_model", "reviewer_model") if isinstance(data.get(k), str)}
    return models


def _ai_variables(root: Path, manifest: Dict[str, Any]) -> List[Dict[str, Any]]:
    models = _agent_models(root)
    default_model = (manifest.get("ai") or {}).get("default_model")
    if isinstance(default_model, str):
        models.add(default_model)
    prefixes = {m.split(":", 1)[0] for m in models if ":" in m}
    variables = []
    for provider in ai_specs.MODEL_PROVIDERS:
        if not prefixes & set(provider.prefixes):
            continue
        first, *others = provider.api_key_env
        variables.append(_variable(
            first, f"{provider.name} API key, read by the provider's SDK.", True, True,
            f"ai ({provider.name} models)", alternatives=tuple(others),
        ))
    return variables


def _merged(variables: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One entry per name, where the first one was listed. A variable two modules read is required when either
    needs it (auth reads KIRAK_AUTH_ENCRYPTION_KEYS with a default, integrations without one): the entry that
    requires it gives the purpose, and needed_by names every reader."""
    by_name: Dict[str, Dict[str, Any]] = {}
    for variable in variables:
        first = by_name.get(variable["name"])
        if first is None:
            by_name[variable["name"]] = variable
            continue
        first["needed_by"] = f"{first['needed_by']}, {variable['needed_by']}"
        if variable["required"] and not first["required"]:
            first.update(required=True, purpose=variable["purpose"], default=variable["default"])
    return list(by_name.values())


def env_requirements(root: Path, env_names: Optional[Iterable[str]] = None) -> Tuple[List[Dict[str, Any]], List[Problem]]:
    """Every environment variable the project needs, given its kirak.json and agents.

    With env_names, each variable also says whether it is set, and every required one
    that is not is an `env_missing` error.
    """
    problems: List[Problem] = []
    manifest = read_manifest(root, problems)
    listed = manifest.get("modules")
    enabled = set(listed) if isinstance(listed, list) else set()

    variables = [_declared(spec, CORE, manifest) for spec in core_specs.ENV_VARS]
    for module in specs.MODULES:
        if not (module.always_enabled or module.name in enabled):
            continue
        variables.extend(_declared(spec, module.name, manifest) for spec in module.env_vars)
        for kind in module.provider_kinds:
            variables.extend(_provider_variables(root, kind, manifest))
    variables.extend(_social_variables(manifest))
    if "ai" in enabled:
        variables.extend(_ai_variables(root, manifest))
    variables = _merged(variables)

    if env_names is None:
        return variables, problems

    names = set(env_names)
    for variable in variables:
        variable["set"] = any(n in names for n in [variable["name"], *variable["alternatives"]])
        if variable["required"] and not variable["set"]:
            problems.append(error(ENV_MISSING, _missing_text(variable), path=variable["name"]))
    return variables, problems


def declared_secret_names() -> Set[str]:
    """Names of the declared variables that hold secrets (for output redaction)."""
    names = {v.name for v in core_specs.ENV_VARS if v.secret}
    for module in specs.MODULES:
        names |= {v.name for v in module.env_vars if v.secret}
    for provider in ai_specs.MODEL_PROVIDERS:
        names |= set(provider.api_key_env)
    return names


def project_secret_names(root: Path) -> Set[str]:
    """Names of the secrets this project reads, with the alternatives they accept.

    Adds the instance and social login secrets that declared_secret_names() cannot list,
    because their names come from the project's kirak.json.
    """
    variables, _ = env_requirements(root)
    return {name for v in variables if v["secret"] for name in (v["name"], *v["alternatives"])}

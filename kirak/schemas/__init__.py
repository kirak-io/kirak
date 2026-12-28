# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
JSON Schemas of Kirak's config files, shipped with the package.

    models.schema.json   a whole models.json          -> $ref model.schema.json per model
    model.schema.json    one model (also a file in a models/ directory)
    manifest.schema.json kirak.json (and kirak.local.json, merged over it)
    agent.schema.json    one file in agents/
    mcp.schema.json      one file in mcp/ (an MCP server)   -> $ref tools.schema.json
    tools.schema.json    a "tools" map (name -> options), $ref'd by files that offer tools
    integration_profile.schema.json  one service profile (kirak/integrations/profiles/, integrations/)

These files are the single source for the shape of each config file: the loaders
validate with them, `kirak schema` exports them for editors and coding agents.
References between the files are resolved locally, never over the network.
"""
from __future__ import annotations

import copy
import functools
import json
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Iterator, List, Optional

if TYPE_CHECKING:
    from jsonschema import Draft7Validator, ValidationError
    from referencing import Registry

SCHEMA_NAMES = ("models", "model", "manifest", "agent", "mcp", "tools", "integration_profile")

# Key a config file may carry to point editors at its schema; loaders drop it.
SCHEMA_KEY = "$schema"

# Stamped on exported copies so a project can tell they came from another version.
VERSION_KEY = "x-kirak-version"

# Directory in a project that `kirak schema` exports the schemas to.
EXPORT_DIR = ".kirak"

# Per-keyword messages shown instead of jsonschema's generic ones, e.g.
# {"pattern": "'name' must be lowercase ..."}. Prefixed with x- so editors ignore it.
ERROR_MESSAGES_KEY = "x-kirak-errors"


def file_name(name: str) -> str:
    """File name of schema `name`, e.g. "models.schema.json"."""
    if name not in SCHEMA_NAMES:
        raise ValueError(f"Unknown schema '{name}'. Known schemas: {', '.join(SCHEMA_NAMES)}")
    return f"{name}.schema.json"


@functools.lru_cache(maxsize=None)
def _packaged(name: str) -> Dict[str, Any]:
    text = resources.files(__name__).joinpath(file_name(name)).read_text(encoding="utf-8")
    return json.loads(text)


def load_schema(name: str) -> Dict[str, Any]:
    """Return a copy of the packaged schema `name` (models, model, manifest, agent, mcp or tools)."""
    return copy.deepcopy(_packaged(name))


@functools.lru_cache(maxsize=None)
def _registry() -> Registry:
    # Imported here: every kirak command imports this module, and few validate before their first output
    from referencing import Registry, Resource
    from referencing.jsonschema import DRAFT7

    # Keyed by file name, so a relative "$ref": "model.schema.json" resolves here.
    return Registry().with_resources(
        (file_name(name), Resource.from_contents(_packaged(name), default_specification=DRAFT7))
        for name in SCHEMA_NAMES
    )


@functools.lru_cache(maxsize=None)
def validator(name: str) -> Draft7Validator:
    """A validator for the packaged schema `name`, with references between the files resolved."""
    from jsonschema import Draft7Validator

    return Draft7Validator(_packaged(name), registry=_registry())


def iter_errors(name: str, instance: Any) -> Iterator[ValidationError]:
    """Every validation error of `instance` against schema `name`."""
    return validator(name).iter_errors(instance)


def error_path(error: ValidationError) -> str:
    """Dotted path of the failing value, or "root"."""
    return ".".join(str(part) for part in error.absolute_path) or "root"


def _schema_message(error: ValidationError) -> Optional[str]:
    messages = error.schema.get(ERROR_MESSAGES_KEY) if isinstance(error.schema, dict) else None
    if isinstance(messages, dict):
        return messages.get(error.validator)
    return None


def describe_error(error: ValidationError) -> str:
    """One readable line for a validation error: the schema's own message when it has one."""
    message = _schema_message(error)
    if message is None and error.validator == "required" and isinstance(error.instance, dict):
        missing = [name for name in error.validator_value if name not in error.instance]
        message = f"missing required fields: {', '.join(missing)}"
    if message is None:
        message = error.message
    path = error_path(error)
    if path == "root":
        return message
    return f"{message} (at '{path}')"


def strip_schema_key(data: Any) -> Any:
    """Drop the top-level "$schema" key from a loaded config object; other values pass through."""
    if isinstance(data, dict) and SCHEMA_KEY in data:
        return {key: value for key, value in data.items() if key != SCHEMA_KEY}
    return data


def stale_exports(project_root: Path, kirak_version: str) -> List[Path]:
    """Schemas a project exported to .kirak/ (with `kirak schema`) from another Kirak version.

    A file that is unreadable or has no version stamp counts as stale. Missing files
    are not reported: exporting is optional.
    """
    stale = []
    for name in SCHEMA_NAMES:
        path = project_root / EXPORT_DIR / file_name(name)
        if not path.is_file():
            continue
        try:
            exported = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            stale.append(path)
            continue
        if not isinstance(exported, dict) or exported.get(VERSION_KEY) != kirak_version:
            stale.append(path)
    return stale


def export_schema(name: str, kirak_version: str) -> Dict[str, Any]:
    """The schema `name` stamped with the Kirak version it came from, for writing to a project."""
    schema = load_schema(name)
    schema[VERSION_KEY] = kirak_version
    return schema


__all__ = [
    "SCHEMA_NAMES",
    "SCHEMA_KEY",
    "VERSION_KEY",
    "EXPORT_DIR",
    "file_name",
    "load_schema",
    "validator",
    "iter_errors",
    "describe_error",
    "error_path",
    "strip_schema_key",
    "export_schema",
    "stale_exports",
]

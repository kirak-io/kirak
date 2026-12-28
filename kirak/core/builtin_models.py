# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Kirak's own tables: which bundled models files a project gets, in merge order.

The runtime (CRUD engine), migrations (`kirak db`) and validation all read this one list,
built from the module specs, so a module's tables cannot be known to one of them and
missing from another (kirak_rate_limits was never migrated; ai_conversations was neither
migrated nor known to the runtime).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

from kirak.core.utils.ids import is_uuid_id

PACKAGE_DIR = Path(__file__).resolve().parent.parent
CORE_MODELS_FILE = "core/core_models.json"
# The membership table of tenant scoping: a template, not in builtin_models_files(). Only
# tenant_models() reads it, since the table exists only with tenant models and its tenant_id
# takes the type of the app's tenant columns.
TENANT_MODELS_FILE = "auth/tenant_models.json"
TENANT_MEMBERS_MODEL = "auth_tenant_members"
_TENANT_ID_FIELD = "tenant_id"
# A tenant column of type string without max_length is VARCHAR(255) (cli/ddl.py).
_DEFAULT_STRING_LENGTH = 255
_TENANT_TYPES = ("integer", "uuid", "string")
# Fields of Kirak's tables whose column type comes from the app's models, not from Kirak:
# (model, field). makemigrations refuses a change of their type or a shorter max_length, which
# only a change in the app's models causes (cli/diff.py kirak_refusals).
APP_DERIVED_FIELDS = frozenset({(TENANT_MEMBERS_MODEL, _TENANT_ID_FIELD)})


def builtin_models_files(enabled_modules: Iterable[str]) -> List[str]:
    """Bundled models files, relative to the kirak package, lowest precedence first.

    Core tables, then the tables of the enabled modules, then those of the always-on
    modules (auth), which therefore win on a name collision.
    """
    from kirak.catalog import specs

    enabled = {m.lower().strip() for m in enabled_modules}
    optional = [m.models_file for m in specs.MODULES
                if m.models_file and not m.always_enabled and m.name in enabled]
    always = [m.models_file for m in specs.MODULES if m.models_file and m.always_enabled]
    return [CORE_MODELS_FILE, *optional, *always]


def load_builtin_models(enabled_modules: Iterable[str], app_models: Mapping[str, Any]) -> Dict[str, Any]:
    """The built-in models of a project with these modules enabled and these models, merged in
    precedence order. The membership table comes last, with the auth tables, so it overrides an
    app model of the same name like every Kirak table."""
    merged: Dict[str, Any] = {}
    for relative in builtin_models_files(enabled_modules):
        merged.update(json.loads((PACKAGE_DIR / relative).read_text(encoding="utf-8-sig")))
    merged.update(tenant_models(app_models))
    return merged


def tenant_models(app_models: Mapping[str, Any]) -> Dict[str, Any]:
    """The membership table for these app models: none when no model has a "tenant" key; else
    its tenant_id takes the type of the app's tenant columns, and refers to the tenant table
    ("tenant": {"self": true, ...}) when there is one. A logical reference: no database foreign
    key, the app owns the tenant table."""
    columns = _tenant_columns(app_models)
    if not columns:
        return {}
    template = json.loads((PACKAGE_DIR / TENANT_MODELS_FILE).read_text(encoding="utf-8-sig"))
    model = template[TENANT_MEMBERS_MODEL]
    field = model["schema"][_TENANT_ID_FIELD]
    field.update(_tenant_id_type(columns))
    tenant_table = find_tenant_table(app_models)
    if tenant_table is not None:
        field["foreign_key"] = True
        field["relationship"] = {"model": tenant_table, "foreign_key": "id"}
    return {TENANT_MEMBERS_MODEL: model}


def _tenant_columns(app_models: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Model name -> the field config of its tenant column (type, max_length), for every tenant
    model but the membership table. The tenant table's column is its id."""
    columns: Dict[str, Dict[str, Any]] = {}
    for name, config in app_models.items():
        if name == TENANT_MEMBERS_MODEL or not isinstance(config, dict):
            continue
        tenant = config.get("tenant")
        if isinstance(tenant, dict) and tenant.get("self"):
            id_type = "uuid" if is_uuid_id(config) else "integer"
            columns[name] = {"type": id_type}
        elif isinstance(tenant, str):
            columns[name] = (config.get("schema") or {}).get(tenant) or {}
    return columns


def _tenant_id_type(columns: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """type (and max_length for string) of the membership table's tenant_id. The tenant columns
    must agree: one membership list is compared with every one of them, and PostgreSQL does not
    compare an integer with a string. kirak validate reports a mismatch (tenant_type_mismatch);
    a runtime that loads such models fails here instead of answering wrong at request time."""
    types = {name: col.get("type", "string") for name, col in columns.items()}
    found = sorted(set(types.values()))
    if len(found) != 1 or found[0] not in _TENANT_TYPES:
        listed = ", ".join(f"{name}: {kind}" for name, kind in sorted(types.items()))
        raise ValueError(
            f"The tenant columns must all be integer, all uuid or all string; found {listed}. "
            f"Run kirak validate."
        )
    if found[0] != "string":
        return {"type": found[0]}
    length = max(col.get("max_length") or _DEFAULT_STRING_LENGTH for col in columns.values())
    return {"type": "string", "max_length": length}


def find_tenant_table(app_models: Mapping[str, Any]) -> Optional[str]:
    """The name of the app's tenant table ("tenant": {"self": true, ...}), or None."""
    for name, config in app_models.items():
        tenant = config.get("tenant") if isinstance(config, dict) else None
        if isinstance(tenant, dict) and tenant.get("self"):
            return name
    return None

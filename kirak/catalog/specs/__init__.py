# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Specs of Kirak's built-in modules and providers.

They live here, not inside each module's package: importing kirak.ai (or any module
package) imports that module's dependencies, and the catalog must list a module whose
extra is not installed. These files import nothing but kirak.catalog.types.

A module's code reads its own facts from here (the provider registries build their
built-in tables from these specs; provider classes take SECRET_FIELDS from them), and
tests/test_catalog checks every spec against the code it describes.
"""
from typing import Dict, Tuple

from kirak.catalog.types import BuiltinTableEntry, ModuleSpec, ProviderKindSpec

from . import ai, auth, integrations, mcp, monitoring, notifications, payments, scheduler, storage, vector

MODULES: Tuple[ModuleSpec, ...] = (
    auth.MODULE,
    ai.MODULE,
    integrations.MODULE,
    mcp.MODULE,
    monitoring.MODULE,
    notifications.MODULE,
    payments.MODULE,
    scheduler.MODULE,
    storage.MODULE,
    vector.MODULE,
)

MODULES_BY_NAME: Dict[str, ModuleSpec] = {m.name: m for m in MODULES}


def builtin_table(kind: ProviderKindSpec) -> Dict[str, BuiltinTableEntry]:
    """The ProviderRegistry built-in table of a provider set: type -> (class path, pip extra)."""
    return {p.type: (p.class_path, p.pip_extra) for p in kind.providers}


def provider_kind(module: str, kind: str = "") -> ProviderKindSpec:
    """A module's provider set by name ("" for a module with a single set)."""
    for candidate in MODULES_BY_NAME[module].provider_kinds:
        if candidate.name == kind:
            return candidate
    raise KeyError(f"module '{module}' has no provider set '{kind}'")

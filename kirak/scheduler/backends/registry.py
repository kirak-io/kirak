# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Built-in scheduler backend types. Classes are imported lazily on first use."""

from kirak.catalog.specs import builtin_table, provider_kind
from kirak.core.providers import BuiltinTable, ProviderRegistry

from .base import QueueBackend

DATABASE_TYPE = "database"

# Declared in kirak/catalog/specs/scheduler.py.
BUILTIN_BACKENDS: BuiltinTable = builtin_table(provider_kind("scheduler"))


def create_scheduler_registry() -> ProviderRegistry:
    return ProviderRegistry("scheduler", QueueBackend, BUILTIN_BACKENDS)

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Built-in storage provider types. Classes are imported lazily on first use."""

from kirak.catalog.specs import builtin_table, provider_kind
from kirak.core.providers import BuiltinTable, ProviderRegistry

from .base import StorageProvider

# Declared in kirak/catalog/specs/storage.py.
BUILTIN_PROVIDERS: BuiltinTable = builtin_table(provider_kind("storage"))


def create_storage_registry() -> ProviderRegistry:
    return ProviderRegistry("storage", StorageProvider, BUILTIN_PROVIDERS)

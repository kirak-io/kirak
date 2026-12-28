# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Built-in integration provider types. The types are declared in kirak/catalog/specs/integrations.py."""

from kirak.catalog.specs import builtin_table, provider_kind
from kirak.core.providers import BuiltinTable, ProviderRegistry

from .base import IntegrationProvider

BUILTIN_PROVIDERS: BuiltinTable = builtin_table(provider_kind("integrations"))


def create_integrations_registry() -> ProviderRegistry:
    return ProviderRegistry("integrations", IntegrationProvider, BUILTIN_PROVIDERS)

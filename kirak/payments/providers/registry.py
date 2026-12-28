# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Built-in payment provider types. Classes are imported lazily on first use.

The types are declared in kirak/catalog/specs/payments.py."""

from kirak.catalog.specs import builtin_table, provider_kind
from kirak.core.providers import BuiltinTable, ProviderRegistry

from .base import PaymentProvider

BUILTIN_PROVIDERS: BuiltinTable = builtin_table(provider_kind("payments"))


def create_payments_registry() -> ProviderRegistry:
    return ProviderRegistry("payments", PaymentProvider, BUILTIN_PROVIDERS)

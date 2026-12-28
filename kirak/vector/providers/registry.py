# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Built-in vector provider types, one registry per category. Classes are imported lazily."""

from kirak.catalog.specs import builtin_table, provider_kind
from kirak.core.providers import BuiltinTable, ProviderRegistry

from .base import EmbeddingProvider, VectorStoreProvider

CATEGORIES = ("store", "embedding")

# Pinecone and the embedding providers are plain httpx REST calls -- no extra packages to install.
# Declared in kirak/catalog/specs/vector.py.
STORE_BUILTINS: BuiltinTable = builtin_table(provider_kind("vector", "store"))

EMBEDDING_BUILTINS: BuiltinTable = builtin_table(provider_kind("vector", "embedding"))


def create_vector_registries() -> dict:
    """One registry per category, keyed by category name."""
    return {
        "store": ProviderRegistry("vector_store", VectorStoreProvider, STORE_BUILTINS),
        "embedding": ProviderRegistry("vector_embedding", EmbeddingProvider, EMBEDDING_BUILTINS),
    }

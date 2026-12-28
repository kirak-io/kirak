# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Provider interfaces and registries for the vector module.

Two independent categories, each mapping a kirak.json provider "type" to a class:
"store" (vector databases) and "embedding" (text-to-vector models).
"""

from .base import EmbeddingProvider, VectorStoreProvider
from .registry import CATEGORIES, create_vector_registries

__all__ = [
    "EmbeddingProvider",
    "VectorStoreProvider",
    "CATEGORIES",
    "create_vector_registries",
]

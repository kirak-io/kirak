# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Base classes for vector store and embedding providers.

A store provider raises KirakException (code VECTOR_STORE_ERROR) on failure; an
embedding provider raises KirakException (code EMBEDDING_ERROR). Returning at all
means the call worked.
"""

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional, Tuple

from kirak.core.exceptions import ConfigurationError
from kirak.core.provider_check import ProviderCheckMixin
from kirak.core.providers import TimedProviderMixin


class _VectorProvider(TimedProviderMixin, ProviderCheckMixin, ABC):
    """
    Shared behaviour of the store and embedding provider base classes.

    TimedProviderMixin times every public async method for monitoring (provider_duration_ms).
    A provider must therefore not call its own public methods from another public method --
    that time would be counted twice; share private helpers instead.

    Class attributes a provider declares:
        TYPE_NAME:     the "type" string used in kirak.json.
        SECRET_FIELDS: config fields read from env vars, never from kirak.json.
                       Field F on store instance "pine" is read from
                       KIRAK_VECTOR_STORE_PINE_F; on embedding instance "openai"
                       from KIRAK_VECTOR_EMBEDDING_OPENAI_F.
    """

    TYPE_NAME: str = ""
    SECRET_FIELDS: Tuple[str, ...] = ()
    # kirak.json section the provider is configured under, for error messages.
    CONFIG_SECTION: str = "vector"

    def __init__(self, config: Dict[str, Any], vector: Any = None):
        self.config = config
        self.vector = vector

    @property
    def instance_name(self) -> str:
        """The kirak.json instance name; falls back to the type when built directly."""
        return self.config.get("name") or self.TYPE_NAME

    def _require(self, *fields: str) -> None:
        """Fail early when a required config field is missing."""
        missing = [f for f in fields if not self.config.get(f)]
        if missing:
            raise ConfigurationError(
                f"Vector provider '{self.instance_name}' is missing: {', '.join(missing)}",
                config_key=f"{self.CONFIG_SECTION}.providers.{self.instance_name}",
            )

    def _int_setting(self, key: str, default: int, minimum: int) -> int:
        """An integer config field with a default; fail early when it is not an int >= minimum."""
        value = self.config.get(key, default)
        # bool is an int subclass; true must not pass as 1.
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            raise ConfigurationError(
                f"Vector provider '{self.instance_name}': {key} must be an integer >= {minimum}",
                config_key=f"{self.CONFIG_SECTION}.providers.{self.instance_name}.{key}",
            )
        return value


class VectorStoreProvider(_VectorProvider):
    """
    Abstract base class for vector store providers.

    A vector item is {"id": str, "values": List[float], "metadata": dict | None}.
    A query match is {"id": str, "score": float, "metadata": dict | None}.
    """

    CONFIG_SECTION = "vector.store"

    @abstractmethod
    async def create_index(
        self, name: str, dimensions: int, metric: str = "cosine", **kwargs: Any
    ) -> Dict[str, Any]:
        """Create an index. Returns the index description (see describe_index)."""

    @abstractmethod
    async def delete_index(self, name: str) -> None:
        """Delete an index and every vector in it."""

    @abstractmethod
    async def list_indexes(self) -> List[Dict[str, Any]]:
        """Return a description of every index (see describe_index)."""

    @abstractmethod
    async def describe_index(self, name: str) -> Dict[str, Any]:
        """
        Return {"name": str, "dimensions": int, "metric": str, "ready": bool} plus any provider extras
        (Pinecone's host, S3 Vectors' arn); ready: the index takes upserts and queries.
        Raises KirakException (VECTOR_INDEX_NOT_FOUND, 404) for an unknown index.
        """

    @abstractmethod
    async def upsert(
        self, index: str, vectors: List[Dict[str, Any]], namespace: Optional[str] = None
    ) -> Dict[str, Any]:
        """Insert or replace vectors. Returns {"upserted": int} plus any provider extras."""

    @abstractmethod
    async def delete(
        self,
        index: str,
        ids: Optional[List[str]] = None,
        filter: Optional[Dict[str, Any]] = None,
        namespace: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Delete vectors by id or by metadata filter. Returns {"deleted": int}, the number of ids deleted,
        or {"deleted": None} for a delete by filter (the store does not say how many matched)."""

    @abstractmethod
    async def fetch(
        self, index: str, ids: List[str], namespace: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Return the vector items for the given ids; unknown ids are omitted."""

    @abstractmethod
    async def query(
        self,
        index: str,
        vector: List[float],
        top_k: int = 10,
        filter: Optional[Dict[str, Any]] = None,
        namespace: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Return up to top_k matches, most similar first."""


class EmbeddingProvider(_VectorProvider):
    """Abstract base class for embedding providers."""

    CONFIG_SECTION = "vector.embedding"

    @abstractmethod
    async def embed_query(self, text: str) -> List[float]:
        """Embed one search query."""

    @abstractmethod
    async def embed_documents(self, texts: List[str]) -> List[List[float]]:
        """Embed several documents, returning one vector per text in input order."""

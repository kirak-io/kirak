# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Shared base for embedding providers that call a JSON HTTP API with httpx.

    embed_documents(texts)                     embed_query(text)
      |  split into batch_size chunks            |
      v                                          v
    _embed_batch(chunk, INPUT_DOCUMENT)        _embed_batch([text], INPUT_QUERY)
      |                                          |
      +------------> _post(url, json) <----------+
                       retries via _http.request_json
"""

from abc import abstractmethod
from typing import Any, Dict, List, Optional

from kirak.core.exceptions import ConfigurationError, KirakException

from ._http import DEFAULT_MAX_RETRIES, DEFAULT_TIMEOUT_SECONDS, request_json
from .base import EmbeddingProvider

EMBEDDING_ERROR = "EMBEDDING_ERROR"

INPUT_QUERY = "query"
INPUT_DOCUMENT = "document"

DEFAULT_BATCH_SIZE = 100


class HttpEmbeddingProvider(EmbeddingProvider):
    """
    Config keys shared by every HTTP embedding provider:
        model:       embedding model name (required).
        batch_size:  texts per request for embed_documents (default 100, at most MAX_BATCH_SIZE).
        max_retries: retries after a rate limit, server error or connection failure (default 3).
        timeout:     seconds per request (default 30).
    """

    # Largest batch the provider's API accepts; None means no documented limit.
    MAX_BATCH_SIZE: Optional[int] = None
    LABEL = "Embedding"

    def __init__(self, config: Dict[str, Any], vector: Any = None):
        super().__init__(config, vector)
        self._require("model")
        self.model = self.config["model"]
        self.batch_size = self._int_setting("batch_size", DEFAULT_BATCH_SIZE, minimum=1)
        self.max_retries = self._int_setting("max_retries", DEFAULT_MAX_RETRIES, minimum=0)
        self.timeout = float(self.config.get("timeout", DEFAULT_TIMEOUT_SECONDS))
        if self.MAX_BATCH_SIZE is not None and self.batch_size > self.MAX_BATCH_SIZE:
            raise ConfigurationError(
                f"Embedding provider '{self.instance_name}': batch_size {self.batch_size} exceeds "
                f"the {self.LABEL} limit of {self.MAX_BATCH_SIZE}",
                config_key=f"{self.CONFIG_SECTION}.providers.{self.instance_name}.batch_size",
            )

    @abstractmethod
    async def _embed_batch(self, texts: List[str], input_type: str) -> List[List[float]]:
        """Embed one batch (at most batch_size texts) in a single request, in input order."""

    async def embed_query(self, text: str) -> List[float]:
        return (await self._embed_batch([text], INPUT_QUERY))[0]

    async def embed_documents(self, texts: List[str]) -> List[List[float]]:
        embeddings: List[List[float]] = []
        for start in range(0, len(texts), self.batch_size):
            embeddings.extend(await self._embed_batch(texts[start:start + self.batch_size], INPUT_DOCUMENT))
        return embeddings

    def _check_count(self, embeddings: List[Any], expected: int) -> List[List[float]]:
        if len(embeddings) != expected:
            raise KirakException(
                f"{self.LABEL} returned {len(embeddings)} embeddings for {expected} texts",
                code=EMBEDDING_ERROR, status_code=500,
            )
        return embeddings

    async def _post(self, url: str, json: Dict[str, Any], headers: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        return await request_json(
            "POST", url, json=json, headers=headers, label=self.LABEL, error_code=EMBEDDING_ERROR,
            timeout=self.timeout, max_retries=self.max_retries,
        )

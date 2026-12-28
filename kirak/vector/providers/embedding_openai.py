# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import Any, Dict, List

from kirak.catalog.specs import vector as _specs
from kirak.core.provider_check import CHECK_INCONCLUSIVE, RESOURCE_NOT_FOUND, CheckResult, http_failure, http_get

from ._http_embedding import HttpEmbeddingProvider


class OpenAIEmbeddingProvider(HttpEmbeddingProvider):
    """
    OpenAI embeddings (POST /v1/embeddings), e.g. model "text-embedding-3-small".

    Config keys: model (required); api_key is a secret read from env
    (KIRAK_VECTOR_EMBEDDING_<INSTANCE>_API_KEY); base_url (default the OpenAI API, or any
    OpenAI-compatible endpoint); dimensions (optional, shortens text-embedding-3 vectors);
    plus batch_size, max_retries, timeout (see HttpEmbeddingProvider).
    """

    TYPE_NAME = "openai"
    SECRET_FIELDS = _specs.OPENAI.secret_fields
    MAX_BATCH_SIZE = 2048  # inputs per request accepted by the API
    LABEL = "OpenAI embeddings"
    DEFAULT_BASE_URL = "https://api.openai.com/v1"

    def __init__(self, config: Dict[str, Any], vector: Any = None):
        super().__init__(config, vector)
        self._require("api_key")
        self.base_url = self.config.get("base_url", self.DEFAULT_BASE_URL).rstrip("/")
        self.url = self.base_url + "/embeddings"

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Lists the models the key can use; the configured model must be one of them."""
        response = await http_get(f"{self.base_url}/models", timeout=timeout,
                                  headers={"Authorization": f"Bearer {self.config['api_key']}"})
        if response.status_code == 404:
            return CheckResult.unverified(CHECK_INCONCLUSIVE, f"{self.base_url} has no /models endpoint to check against")
        if not response.is_success:
            return http_failure(response, self.LABEL)
        models = {item.get("id") for item in response.json().get("data") or []}
        if self.model not in models:
            return CheckResult.failed(RESOURCE_NOT_FOUND, f"Model '{self.model}' is not available to this API key")
        return CheckResult.ok(f"{self.LABEL} accepted the API key; model '{self.model}' is available")

    async def _embed_batch(self, texts: List[str], input_type: str) -> List[List[float]]:
        payload: Dict[str, Any] = {"model": self.model, "input": texts, "encoding_format": "float"}
        if self.config.get("dimensions"):
            payload["dimensions"] = self.config["dimensions"]
        body = await self._post(self.url, payload, headers={"Authorization": f"Bearer {self.config['api_key']}"})
        items = sorted(body.get("data") or [], key=lambda item: item.get("index", 0))
        return self._check_count([item.get("embedding") for item in items], len(texts))

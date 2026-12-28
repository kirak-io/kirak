# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import Any, Dict, List, Optional

import httpx

from kirak.catalog.specs import vector as _specs
from kirak.core.provider_check import (
    CREDENTIALS_INVALID,
    RESOURCE_NOT_FOUND,
    CheckResult,
    http_failure,
    http_get,
)

from ._http_embedding import INPUT_QUERY, HttpEmbeddingProvider

# error.details[].reason Google gives for an API key that is not valid.
INVALID_KEY_REASON = "API_KEY_INVALID"


def _error_reason(response: httpx.Response) -> Optional[str]:
    try:
        details = response.json().get("error", {}).get("details") or []
    except (ValueError, AttributeError):
        return None
    return next((d.get("reason") for d in details if isinstance(d, dict) and d.get("reason")), None)


class GoogleEmbeddingProvider(HttpEmbeddingProvider):
    """
    Google Gemini API embeddings (models/<model>:batchEmbedContents), e.g. model
    "gemini-embedding-001". Queries are sent with task type RETRIEVAL_QUERY and documents
    with RETRIEVAL_DOCUMENT, so retrieval-tuned models embed each side correctly.

    Config keys: model (required, with or without the "models/" prefix); api_key is a secret
    read from env (KIRAK_VECTOR_EMBEDDING_<INSTANCE>_API_KEY); dimensions (optional output
    dimensionality); plus batch_size, max_retries, timeout (see HttpEmbeddingProvider).
    """

    TYPE_NAME = "google"
    SECRET_FIELDS = _specs.GOOGLE.secret_fields
    # The API rejects larger batchEmbedContents calls; the limit is not on the API reference page.
    MAX_BATCH_SIZE = 100
    LABEL = "Google embeddings"
    BASE_URL = "https://generativelanguage.googleapis.com/v1beta"

    def __init__(self, config: Dict[str, Any], vector: Any = None):
        super().__init__(config, vector)
        self._require("api_key")
        self.model_path = self.model if self.model.startswith("models/") else f"models/{self.model}"
        self.url = f"{self.BASE_URL}/{self.model_path}:batchEmbedContents"

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Gets the configured model, which needs a valid key and an existing model."""
        response = await http_get(f"{self.BASE_URL}/{self.model_path}", timeout=timeout,
                                  headers={"x-goog-api-key": self.config["api_key"]})
        if response.is_success:
            return CheckResult.ok(f"{self.LABEL} accepted the API key; model '{self.model}' is available")
        if response.status_code == 404:
            return CheckResult.failed(RESOURCE_NOT_FOUND, f"Model '{self.model}' does not exist")
        if _error_reason(response) == INVALID_KEY_REASON:
            # Google answers an invalid key with 400 INVALID_ARGUMENT, not 401.
            return CheckResult.failed(CREDENTIALS_INVALID, f"{self.LABEL} rejected the API key",
                                      provider_status=response.status_code, provider_code=INVALID_KEY_REASON)
        return http_failure(response, self.LABEL)

    async def _embed_batch(self, texts: List[str], input_type: str) -> List[List[float]]:
        task_type = "RETRIEVAL_QUERY" if input_type == INPUT_QUERY else "RETRIEVAL_DOCUMENT"
        # Top level of each request: batchEmbedContents silently ignores them inside embedContentConfig.
        options: Dict[str, Any] = {"taskType": task_type}
        if self.config.get("dimensions"):
            options["outputDimensionality"] = self.config["dimensions"]
        requests = [
            {"model": self.model_path, "content": {"parts": [{"text": text}]}, **options}
            for text in texts
        ]
        body = await self._post(self.url, {"requests": requests}, headers={"x-goog-api-key": self.config["api_key"]})
        return self._check_count([item.get("values") for item in body.get("embeddings") or []], len(texts))

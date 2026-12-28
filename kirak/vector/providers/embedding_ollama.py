# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import Any, Dict, List

from kirak.core.provider_check import RESOURCE_NOT_FOUND, CheckResult, http_failure, http_get

from ._http_embedding import HttpEmbeddingProvider


class OllamaEmbeddingProvider(HttpEmbeddingProvider):
    """
    Ollama embeddings (POST /api/embed) from a local or self-hosted server, e.g. model
    "nomic-embed-text". No secrets.

    Config keys: model (required); base_url (default http://localhost:11434); plus
    batch_size, max_retries, timeout (see HttpEmbeddingProvider).
    """

    TYPE_NAME = "ollama"
    LABEL = "Ollama embeddings"
    DEFAULT_BASE_URL = "http://localhost:11434"

    def __init__(self, config: Dict[str, Any], vector: Any = None):
        super().__init__(config, vector)
        self.base_url = self.config.get("base_url", self.DEFAULT_BASE_URL).rstrip("/")
        self.url = self.base_url + "/api/embed"

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Lists the server's local models; the configured model must have been pulled."""
        response = await http_get(f"{self.base_url}/api/tags", timeout=timeout)
        if not response.is_success:
            return http_failure(response, self.LABEL)
        names = {item.get("name") for item in response.json().get("models") or []}
        # A model named without a tag is pulled as "<name>:latest".
        wanted = {self.model} if ":" in self.model else {self.model, f"{self.model}:latest"}
        if not names & wanted:
            return CheckResult.failed(RESOURCE_NOT_FOUND, f"Model '{self.model}' is not pulled on {self.base_url} "
                                                          f"(run: ollama pull {self.model})")
        return CheckResult.ok(f"Ollama at {self.base_url} has model '{self.model}'")

    async def _embed_batch(self, texts: List[str], input_type: str) -> List[List[float]]:
        body = await self._post(self.url, {"model": self.model, "input": texts})
        return self._check_count(body.get("embeddings") or [], len(texts))

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Pinecone serverless vector store over its REST API (httpx; no SDK).

    control plane  https://api.pinecone.io/indexes[/<name>]     create / list / describe / delete
    data plane     https://<index host>/vectors/upsert|fetch|delete, /query
                   (the host comes from describe and is cached per index)
"""

from typing import Any, Dict, List, Optional

from kirak.catalog.specs import vector as _specs
from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.core.provider_check import CheckResult, http_failure, http_get

from . import _http
from ._http import DEFAULT_MAX_RETRIES, DEFAULT_TIMEOUT_SECONDS, request_json
from .base import VectorStoreProvider

STORE_ERROR = "VECTOR_STORE_ERROR"

CONTROL_URL = "https://api.pinecone.io"
# Dated REST version (Pinecone ships one per quarter, each supported >= 12 months). 2026-04 is the
# last version with the dimension/metric/spec create-index body; 2026-07 moved to schema-only.
DEFAULT_API_VERSION = "2026-04"
DEFAULT_CLOUD = "aws"
DEFAULT_REGION = "us-east-1"
DEFAULT_BATCH_SIZE = 100
MAX_BATCH_SIZE = 1000  # vectors per upsert, ids per fetch/delete accepted by the API
DEFAULT_READY_TIMEOUT_SECONDS = 120
READY_POLL_SECONDS = 2.0


class PineconeStoreProvider(VectorStoreProvider):
    """
    Config keys: api_key is a secret read from env (KIRAK_VECTOR_STORE_<INSTANCE>_API_KEY);
    cloud and region for new indexes (default aws / us-east-1); api_version (default 2026-04);
    batch_size (vectors per upsert and ids per fetch/delete request, default 100, at most 1000);
    ready_timeout (seconds create_index waits for the new index to become ready, and delete_index
    for it to be gone, default 120, 0 to not wait); max_retries (default 3); timeout (seconds per request, default 30).
    """

    TYPE_NAME = "pinecone"
    SECRET_FIELDS = _specs.PINECONE.secret_fields
    LABEL = "Pinecone"

    def __init__(self, config: Dict[str, Any], vector: Any = None):
        super().__init__(config, vector)
        self._require("api_key")
        self.cloud = self.config.get("cloud", DEFAULT_CLOUD)
        self.region = self.config.get("region", DEFAULT_REGION)
        self.batch_size = self._int_setting("batch_size", DEFAULT_BATCH_SIZE, minimum=1)
        if self.batch_size > MAX_BATCH_SIZE:
            raise ConfigurationError(
                f"Vector provider '{self.instance_name}': batch_size {self.batch_size} exceeds the "
                f"Pinecone limit of {MAX_BATCH_SIZE}",
                config_key=f"{self.CONFIG_SECTION}.providers.{self.instance_name}.batch_size",
            )
        self.ready_timeout = self._int_setting("ready_timeout", DEFAULT_READY_TIMEOUT_SECONDS, minimum=0)
        self.max_retries = self._int_setting("max_retries", DEFAULT_MAX_RETRIES, minimum=0)
        self.timeout = float(self.config.get("timeout", DEFAULT_TIMEOUT_SECONDS))
        self.headers = {
            "Api-Key": self.config["api_key"],
            "X-Pinecone-API-Version": self.config.get("api_version", DEFAULT_API_VERSION),
        }
        self._hosts: Dict[str, str] = {}

    # ----- control plane -----------------------------------------------------------------

    async def create_index(self, name: str, dimensions: int, metric: str = "cosine", **kwargs: Any) -> Dict[str, Any]:
        body = {
            "name": name,
            "dimension": dimensions,
            "metric": metric,
            "vector_type": "dense",
            "spec": {"serverless": {"cloud": self.cloud, "region": self.region}},
        }
        try:
            created = await self._request("POST", f"{CONTROL_URL}/indexes", json=body)
        except KirakException as exc:
            if exc.details.get("provider_status") == 409:
                raise KirakException(f"Index '{name}' already exists", code="VECTOR_INDEX_EXISTS",
                                     status_code=409) from exc
            raise
        return await self._wait_until_ready(name, created)

    async def delete_index(self, name: str) -> None:
        await self._control(name, "DELETE")
        self._hosts.pop(name, None)
        await self._wait_until_deleted(name)

    async def list_indexes(self) -> List[Dict[str, Any]]:
        body = await self._request("GET", f"{CONTROL_URL}/indexes")
        return [self._describe(item) for item in body.get("indexes") or []]

    async def describe_index(self, name: str) -> Dict[str, Any]:
        return self._describe(await self._control(name, "GET"))

    async def _control(self, name: str, method: str) -> Dict[str, Any]:
        try:
            return await self._request(method, f"{CONTROL_URL}/indexes/{name}")
        except KirakException as exc:
            if exc.details.get("provider_status") == 404:
                raise KirakException(f"Index '{name}' not found", code="VECTOR_INDEX_NOT_FOUND",
                                     status_code=404) from exc
            raise

    async def _wait_until_ready(self, name: str, created: Dict[str, Any]) -> Dict[str, Any]:
        """Poll describe until the new index is ready, so an immediate upsert does not fail."""
        raw = created
        waited = 0.0
        while not (raw.get("status") or {}).get("ready") and waited < self.ready_timeout:
            await _http._sleep(READY_POLL_SECONDS)
            waited += READY_POLL_SECONDS
            raw = await self._control(name, "GET")
        return self._describe(raw)

    async def _wait_until_deleted(self, name: str) -> None:
        """Poll describe until Pinecone's background deletion finishes, so recreating the name
        right away does not fail with VECTOR_INDEX_EXISTS."""
        waited = 0.0
        while waited < self.ready_timeout:
            try:
                await self._control(name, "GET")
            except KirakException as exc:
                if exc.code == "VECTOR_INDEX_NOT_FOUND":
                    return
                raise
            await _http._sleep(READY_POLL_SECONDS)
            waited += READY_POLL_SECONDS

    def _describe(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        if raw.get("host"):
            self._hosts[raw["name"]] = raw["host"]
        return {
            "name": raw.get("name"),
            "dimensions": raw.get("dimension"),
            "metric": raw.get("metric"),
            "ready": bool((raw.get("status") or {}).get("ready")),
            "host": raw.get("host"),
        }

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Lists the project's indexes: no index is configured on the instance (each call names
        one), so the key is what can be proven."""
        response = await http_get(f"{CONTROL_URL}/indexes", timeout=timeout, headers=self.headers)
        if not response.is_success:
            return http_failure(response, self.LABEL)
        count = len(response.json().get("indexes") or [])
        return CheckResult.ok(f"{self.LABEL} accepted the API key ({count} indexes)", indexes=count)

    # ----- data plane --------------------------------------------------------------------

    async def upsert(self, index: str, vectors: List[Dict[str, Any]], namespace: Optional[str] = None) -> Dict[str, Any]:
        base = await self._host(index)
        upserted = 0
        for batch in self._batches(vectors):
            records = [self._record(v) for v in batch]
            body = await self._request("POST", f"{base}/vectors/upsert", json=self._scoped({"vectors": records}, namespace))
            upserted += int(body.get("upsertedCount", len(records)))
        return {"upserted": upserted}

    async def delete(
        self,
        index: str,
        ids: Optional[List[str]] = None,
        filter: Optional[Dict[str, Any]] = None,
        namespace: Optional[str] = None,
    ) -> Dict[str, Any]:
        if (ids is None) == (filter is None):
            raise KirakException("Pinecone deletes by 'ids' or by 'filter', not both", code="INVALID_PARAMS",
                                 status_code=400, details={"field": "ids"})
        base = await self._host(index)
        if filter is not None:
            await self._request("POST", f"{base}/vectors/delete", json=self._scoped({"filter": filter}, namespace))
            return {"deleted": None}
        for batch in self._batches(ids):
            await self._request("POST", f"{base}/vectors/delete", json=self._scoped({"ids": batch}, namespace))
        return {"deleted": len(ids)}

    async def fetch(self, index: str, ids: List[str], namespace: Optional[str] = None) -> List[Dict[str, Any]]:
        base = await self._host(index)
        found: Dict[str, Dict[str, Any]] = {}
        for batch in self._batches(ids):
            params = self._scoped({"ids": batch}, namespace)
            body = await self._request("GET", f"{base}/vectors/fetch", params=params)
            found.update(body.get("vectors") or {})
        return [
            {"id": i, "values": found[i].get("values"), "metadata": found[i].get("metadata")}
            for i in ids if i in found
        ]

    async def query(
        self,
        index: str,
        vector: List[float],
        top_k: int = 10,
        filter: Optional[Dict[str, Any]] = None,
        namespace: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        base = await self._host(index)
        body: Dict[str, Any] = {"vector": vector, "topK": top_k, "includeMetadata": True, "includeValues": False}
        if filter:
            body["filter"] = filter
        result = await self._request("POST", f"{base}/query", json=self._scoped(body, namespace))
        return [
            {"id": m.get("id"), "score": m.get("score"), "metadata": m.get("metadata")}
            for m in result.get("matches") or []
        ]

    # ----- helpers -----------------------------------------------------------------------

    async def _host(self, index: str) -> str:
        if index not in self._hosts:
            self._describe(await self._control(index, "GET"))
        return f"https://{self._hosts[index]}"

    def _batches(self, items: List[Any]) -> List[List[Any]]:
        return [items[start:start + self.batch_size] for start in range(0, len(items), self.batch_size)]

    @staticmethod
    def _record(vector: Dict[str, Any]) -> Dict[str, Any]:
        record = {"id": vector["id"], "values": vector["values"]}
        if vector.get("metadata"):
            record["metadata"] = vector["metadata"]
        return record

    @staticmethod
    def _scoped(body: Dict[str, Any], namespace: Optional[str]) -> Dict[str, Any]:
        if namespace is not None:
            body["namespace"] = namespace
        return body

    async def _request(self, method: str, url: str, **kwargs: Any) -> Dict[str, Any]:
        return await request_json(
            method, url, headers=self.headers, label=self.LABEL, error_code=STORE_ERROR,
            timeout=self.timeout, max_retries=self.max_retries, **kwargs,
        )

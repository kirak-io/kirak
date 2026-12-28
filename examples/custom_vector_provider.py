"""
Custom Vector Store -- Adding a Store to the Vector Module

Adds a new vector store type without modifying Kirak. This one keeps vectors in process
memory: handy for development and tests, and a compact template for wrapping a real
database (Qdrant, Weaviate, Milvus, ...).

A store provider subclasses VectorStoreProvider and implements eight async methods:

    create_index(name, dimensions, metric="cosine")  -> {"name", "dimensions", "metric"}
    delete_index(name)
    list_indexes()                                   -> [description, ...]
    describe_index(name)                             -> {"name", "dimensions", "metric"}
    upsert(index, vectors, namespace=None)           -> {"upserted": n}
    delete(index, ids=None, filter=None, namespace=None)
    fetch(index, ids, namespace=None)                -> [{"id", "values", "metadata"}, ...]
    query(index, vector, top_k=10, filter=None, namespace=None)
                                                     -> [{"id", "score", "metadata"}, ...]

The module does the rest: access rules, parameter checks, embedding "text" items, and the
dimension check (it reads "dimensions" from describe_index). On failure a provider RAISES
KirakException -- VECTOR_INDEX_NOT_FOUND (404) for an unknown index, VECTOR_STORE_ERROR
otherwise.

The class is registered for the "store" category first:

    kirak.vector.register_provider("store", "memory", MemoryVectorStore)

kirak.json:

    {
      "modules": ["vector"],
      "vector": {
        "store": {"default_provider": "dev", "providers": {"dev": {"type": "memory"}}},
        "embedding": {"default_provider": "local",
                      "providers": {"local": {"type": "ollama", "model": "nomic-embed-text"}}}
      }
    }

An embedding provider works the same way: subclass EmbeddingProvider, implement
embed_query(text) and embed_documents(texts), register it for "embedding".

See docs/contributing/adding-a-provider.md for the contract, entry points (publishing this
as a pip package) and testing.
"""

import logging
import math
from typing import Any, Dict, List, Optional

from kirak import create_kirak_app
from kirak.core.exceptions import KirakException
from kirak.vector.providers.base import VectorStoreProvider

logging.basicConfig(level=logging.INFO)


class MemoryVectorStore(VectorStoreProvider):
    """Brute-force cosine search over vectors held in memory. One store per instance."""

    TYPE_NAME = "memory"
    SECRET_FIELDS = ()   # nothing secret; a real database would list e.g. ("api_key",)

    def __init__(self, config: Dict[str, Any], vector: Any = None):
        super().__init__(config, vector)
        self._indexes: Dict[str, Dict[str, Any]] = {}

    async def create_index(self, name: str, dimensions: int, metric: str = "cosine", **kwargs: Any) -> Dict[str, Any]:
        if metric != "cosine":
            raise KirakException("The memory store supports metric 'cosine' only", code="INVALID_PARAMS",
                                 status_code=400, details={"field": "metric"})
        if name in self._indexes:
            raise KirakException(f"Index '{name}' already exists", code="VECTOR_INDEX_EXISTS", status_code=409)
        self._indexes[name] = {"dimensions": dimensions, "items": {}}
        return await self.describe_index(name)

    async def delete_index(self, name: str) -> None:
        self._index(name)
        del self._indexes[name]

    async def list_indexes(self) -> List[Dict[str, Any]]:
        return [await self.describe_index(name) for name in self._indexes]

    async def describe_index(self, name: str) -> Dict[str, Any]:
        return {"name": name, "dimensions": self._index(name)["dimensions"], "metric": "cosine"}

    async def upsert(self, index: str, vectors: List[Dict[str, Any]], namespace: Optional[str] = None) -> Dict[str, Any]:
        items = self._index(index)["items"]
        for v in vectors:
            items[(namespace, v["id"])] = {"id": v["id"], "values": v["values"], "metadata": v.get("metadata")}
        return {"upserted": len(vectors)}

    async def delete(self, index: str, ids: Optional[List[str]] = None, filter: Optional[Dict[str, Any]] = None,
                     namespace: Optional[str] = None) -> Dict[str, Any]:
        items = self._index(index)["items"]
        doomed = [k for k, v in items.items()
                  if k[0] == namespace and (v["id"] in (ids or []) or (filter and _matches(v, filter)))]
        for key in doomed:
            del items[key]
        return {"deleted": len(doomed)}

    async def fetch(self, index: str, ids: List[str], namespace: Optional[str] = None) -> List[Dict[str, Any]]:
        items = self._index(index)["items"]
        return [items[(namespace, i)] for i in ids if (namespace, i) in items]

    async def query(self, index: str, vector: List[float], top_k: int = 10, filter: Optional[Dict[str, Any]] = None,
                    namespace: Optional[str] = None) -> List[Dict[str, Any]]:
        candidates = [v for (ns, _), v in self._index(index)["items"].items()
                      if ns == namespace and (not filter or _matches(v, filter))]
        scored = sorted(({"id": v["id"], "score": _cosine(v["values"], vector), "metadata": v["metadata"]}
                         for v in candidates), key=lambda m: m["score"], reverse=True)
        return scored[:top_k]

    def _index(self, name: str) -> Dict[str, Any]:
        if name not in self._indexes:
            raise KirakException(f"Index '{name}' not found", code="VECTOR_INDEX_NOT_FOUND", status_code=404)
        return self._indexes[name]


def _cosine(a: List[float], b: List[float]) -> float:
    norm = math.hypot(*a) * math.hypot(*b)
    return sum(x * y for x, y in zip(a, b)) / norm if norm else 0.0


def _matches(item: Dict[str, Any], flt: Dict[str, Any]) -> bool:
    """Equality filter only: {"key": value} or {"key": {"$eq": value}}."""
    metadata = item.get("metadata") or {}
    return all(metadata.get(k) == (v["$eq"] if isinstance(v, dict) else v) for k, v in flt.items())


async def on_kirak_ready(kirak):
    kirak.vector.register_provider("store", "memory", MemoryVectorStore)


app = create_kirak_app(
    models_path="./models/",
    on_kirak_ready=on_kirak_ready,
)


if __name__ == "__main__":
    import uvicorn

    print("Custom Vector Store Example")
    print("Docs: http://localhost:8000/docs")
    print("Add to kirak.json: vector.store = {'default_provider': 'dev', 'providers': {'dev': {'type': 'memory'}}}")
    uvicorn.run("custom_vector_provider:app", host="0.0.0.0", port=8000, reload=True)

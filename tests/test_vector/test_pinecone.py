# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Pinecone store provider against an in-process fake of the Pinecone REST API."""
import json
import math
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest

from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.core.manifest import VectorManifest
from kirak.core.providers import assert_provider_conforms
from kirak.vector import Vector
from kirak.vector.providers import VectorStoreProvider
from kirak.vector.providers.pinecone import PineconeStoreProvider

SYSTEM = {"role": "system", "user_id": None}
USER = {"role": "user", "user_id": "42"}


def _error(status, code, message):
    return httpx.Response(status, json={"status": status, "error": {"code": code, "message": message}})


class _FakePinecone:
    """Control plane at api.pinecone.io, data plane at <name>.svc.test. New indexes start not ready;
    a deleted index stays listed as Terminating for polls_until_gone describe calls, as on Pinecone."""

    def __init__(self, polls_until_ready=1, polls_until_gone=0):
        self.indexes = {}
        self.polls_until_ready = polls_until_ready
        self.polls_until_gone = polls_until_gone

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        if request.url.host == "api.pinecone.io":
            return self._control(request, body)
        return self._data(request.url.host.split(".")[0], request, body)

    def _control(self, request, body):
        parts = request.url.path.strip("/").split("/")
        if request.method == "GET" and parts == ["indexes"]:
            return httpx.Response(200, json={"indexes": [self._describe(n) for n in self.indexes]})
        if request.method == "POST" and parts == ["indexes"]:
            if body["name"] in self.indexes:
                return _error(409, "ALREADY_EXISTS", "Resource already exists")
            self.indexes[body["name"]] = {"create": body, "polls": 0, "ns": {}}
            return httpx.Response(201, json=self._describe(body["name"]))
        name = parts[1]
        if name not in self.indexes:
            return _error(404, "NOT_FOUND", f"Index {name} not found.")
        if request.method == "DELETE":
            if self.polls_until_gone:
                self.indexes[name]["terminating_polls"] = 0
            else:
                del self.indexes[name]
            return httpx.Response(202)
        idx = self.indexes[name]
        if "terminating_polls" in idx:
            idx["terminating_polls"] += 1
            if idx["terminating_polls"] > self.polls_until_gone:
                del self.indexes[name]
                return _error(404, "NOT_FOUND", f"Index {name} not found.")
            return httpx.Response(200, json=self._describe(name))
        idx["polls"] += 1
        return httpx.Response(200, json=self._describe(name))

    def _describe(self, name):
        idx = self.indexes[name]
        ready = idx["polls"] >= self.polls_until_ready and "terminating_polls" not in idx
        state = "Terminating" if "terminating_polls" in idx else "Ready" if ready else "Initializing"
        return {
            "name": name, "dimension": idx["create"]["dimension"], "metric": idx["create"]["metric"],
            "host": f"{name}.svc.test", "spec": idx["create"]["spec"],
            "status": {"ready": ready, "state": state},
        }

    def _data(self, name, request, body):
        items = self.indexes[name]["ns"]
        path = request.url.path
        if path == "/vectors/upsert":
            ns = items.setdefault(body.get("namespace", ""), {})
            for v in body["vectors"]:
                ns[v["id"]] = v
            return httpx.Response(200, json={"upsertedCount": len(body["vectors"])})
        if path == "/vectors/fetch":
            query = parse_qs(request.url.query.decode())
            ns = items.get(query.get("namespace", [""])[0], {})
            return httpx.Response(200, json={"vectors": {i: ns[i] for i in query["ids"] if i in ns}})
        if path == "/vectors/delete":
            ns = items.get(body.get("namespace", ""), {})
            for i in body.get("ids", []):
                ns.pop(i, None)
            if "filter" in body:
                for key in [k for k, v in ns.items() if _matches(v.get("metadata", {}), body["filter"])]:
                    del ns[key]
            return httpx.Response(200, json={})
        if path == "/query":
            ns = items.get(body.get("namespace", ""), {})
            hits = [v for v in ns.values() if _matches(v.get("metadata", {}), body.get("filter", {}))]
            hits.sort(key=lambda v: math.dist(v["values"], body["vector"]))
            return httpx.Response(200, json={"matches": [
                {"id": v["id"], "score": 1 - math.dist(v["values"], body["vector"]), "metadata": v.get("metadata"),
                 "values": v["values"]} for v in hits[:body["topK"]]]})
        return httpx.Response(404)


def _matches(metadata, flt):
    return all(metadata.get(k) == (v["$eq"] if isinstance(v, dict) else v) for k, v in flt.items())


def _pinecone(**config):
    return PineconeStoreProvider({"name": "pine", "api_key": "pc-key", **config})


async def _ready_index(provider, name="docs", dims=3):
    await provider.create_index(name, dims)


class TestConfig:
    def test_conforms(self):
        assert_provider_conforms(PineconeStoreProvider, VectorStoreProvider)

    def test_api_key_required(self):
        with pytest.raises(ConfigurationError, match="missing: api_key"):
            _pinecone(api_key=None)

    def test_batch_size_capped(self):
        _pinecone(batch_size=1000)
        with pytest.raises(ConfigurationError, match="limit of 1000"):
            _pinecone(batch_size=1001)

    def test_headers(self):
        assert _pinecone().headers == {"Api-Key": "pc-key", "X-Pinecone-API-Version": "2026-04"}
        assert _pinecone(api_version="2026-07").headers["X-Pinecone-API-Version"] == "2026-07"


class TestIndexes:
    async def test_create_waits_until_ready(self, server):
        fake = _FakePinecone(polls_until_ready=2)
        srv = server(fake)
        description = await _pinecone(cloud="gcp", region="europe-west4").create_index("docs", 1536, "dotproduct")
        assert description == {"name": "docs", "dimensions": 1536, "metric": "dotproduct", "ready": True,
                               "host": "docs.svc.test"}
        assert fake.indexes["docs"]["create"] == {
            "name": "docs", "dimension": 1536, "metric": "dotproduct", "vector_type": "dense",
            "spec": {"serverless": {"cloud": "gcp", "region": "europe-west4"}},
        }
        assert srv.sleeps == [2.0, 2.0]
        assert srv.requests[0].headers["api-key"] == "pc-key"

    async def test_create_does_not_wait_past_the_timeout(self, server):
        server(_FakePinecone(polls_until_ready=100))
        description = await _pinecone(ready_timeout=4).create_index("docs", 3)
        assert description["ready"] is False

    async def test_create_existing_is_409(self, server):
        server(_FakePinecone())
        provider = _pinecone()
        await provider.create_index("docs", 3)
        with pytest.raises(KirakException) as exc_info:
            await provider.create_index("docs", 3)
        assert (exc_info.value.code, exc_info.value.status_code) == ("VECTOR_INDEX_EXISTS", 409)

    async def test_describe_list_delete(self, server):
        server(_FakePinecone())
        provider = _pinecone()
        await provider.create_index("a", 3)
        await provider.create_index("b", 4, "euclidean")
        assert [(i["name"], i["dimensions"], i["metric"]) for i in await provider.list_indexes()] == [
            ("a", 3, "cosine"), ("b", 4, "euclidean")]
        await provider.delete_index("a")
        assert [i["name"] for i in await provider.list_indexes()] == ["b"]

    async def test_delete_waits_until_gone(self, server):
        srv = server(_FakePinecone(polls_until_gone=2))
        provider = _pinecone()
        await provider.create_index("docs", 3)
        srv.sleeps.clear()
        await provider.delete_index("docs")
        assert await provider.list_indexes() == []
        assert srv.sleeps == [2.0, 2.0]

    async def test_delete_then_recreate_same_name(self, server):
        server(_FakePinecone(polls_until_gone=2))
        provider = _pinecone()
        await provider.create_index("docs", 3)
        await provider.delete_index("docs")
        assert (await provider.create_index("docs", 4))["dimensions"] == 4

    async def test_delete_does_not_wait_past_the_timeout(self, server):
        srv = server(_FakePinecone(polls_until_gone=100))
        provider = _pinecone(ready_timeout=4)
        await provider.create_index("docs", 3)
        srv.sleeps.clear()
        await provider.delete_index("docs")
        assert srv.sleeps == [2.0, 2.0]

    @pytest.mark.parametrize("op", ["describe_index", "delete_index"])
    async def test_unknown_index_is_404(self, server, op):
        server(_FakePinecone())
        with pytest.raises(KirakException) as exc_info:
            await getattr(_pinecone(), op)("missing")
        assert (exc_info.value.code, exc_info.value.status_code) == ("VECTOR_INDEX_NOT_FOUND", 404)


class TestData:
    async def test_upsert_query_fetch_in_namespaces(self, server):
        fake = _FakePinecone()
        server(fake)
        provider = _pinecone()
        await _ready_index(provider)
        await provider.upsert("docs", [
            {"id": "a", "values": [1, 0, 0], "metadata": {"lang": "en"}},
            {"id": "b", "values": [0, 1, 0], "metadata": None},
        ], namespace="t1")
        await provider.upsert("docs", [{"id": "c", "values": [1, 0, 0], "metadata": None}])

        matches = await provider.query("docs", [1, 0, 0], top_k=5, namespace="t1")
        assert [m["id"] for m in matches] == ["a", "b"]
        assert set(matches[0]) == {"id", "score", "metadata"}
        assert matches[0]["metadata"] == {"lang": "en"}
        assert [m["id"] for m in await provider.query("docs", [1, 0, 0])] == ["c"]
        assert [m["id"] for m in await provider.query("docs", [1, 0, 0], filter={"lang": {"$eq": "en"}},
                                                      namespace="t1")] == ["a"]

        fetched = await provider.fetch("docs", ["b", "missing", "a"], namespace="t1")
        assert fetched == [{"id": "b", "values": [0, 1, 0], "metadata": None},
                           {"id": "a", "values": [1, 0, 0], "metadata": {"lang": "en"}}]
        assert "metadata" not in fake.indexes["docs"]["ns"]["t1"]["b"]

    async def test_large_upsert_and_fetch_are_batched(self, server):
        srv = server(_FakePinecone())
        provider = _pinecone(batch_size=2)
        await _ready_index(provider)
        before = len(srv.requests)
        result = await provider.upsert("docs", [{"id": str(i), "values": [i, 0, 0]} for i in range(5)])
        assert result == {"upserted": 5}
        assert len(srv.requests) - before == 3
        assert len(await provider.fetch("docs", [str(i) for i in range(5)])) == 5

    async def test_delete_by_ids_and_by_filter(self, server):
        server(_FakePinecone())
        provider = _pinecone()
        await _ready_index(provider)
        await provider.upsert("docs", [{"id": "a", "values": [1, 0, 0], "metadata": {"k": 1}},
                                       {"id": "b", "values": [0, 1, 0], "metadata": {"k": 2}},
                                       {"id": "c", "values": [0, 0, 1], "metadata": {"k": 2}}])
        assert await provider.delete("docs", ids=["a"]) == {"deleted": 1}
        assert await provider.delete("docs", filter={"k": {"$eq": 2}}) == {"deleted": None}
        assert await provider.fetch("docs", ["a", "b", "c"]) == []

    async def test_delete_with_both_refused(self, server):
        server(_FakePinecone())
        with pytest.raises(KirakException) as exc_info:
            await _pinecone().delete("docs", ids=["a"], filter={"k": 1})
        assert exc_info.value.code == "INVALID_PARAMS"

    async def test_host_is_resolved_once(self, server):
        srv = server(_FakePinecone())
        provider = _pinecone()
        await _ready_index(provider)
        provider._hosts.clear()
        for _ in range(3):
            await provider.query("docs", [1, 0, 0])
        describes = [r for r in srv.requests if r.url.host == "api.pinecone.io" and r.method == "GET"]
        assert len(describes) == 2  # one while creating, one to resolve the host again

    async def test_data_call_to_unknown_index_is_404(self, server):
        server(_FakePinecone())
        with pytest.raises(KirakException) as exc_info:
            await _pinecone().query("missing", [1, 0, 0])
        assert exc_info.value.code == "VECTOR_INDEX_NOT_FOUND"

    async def test_server_error_is_retried_then_store_error(self, server):
        srv = server(_error(503, "UNAVAILABLE", "try later"))
        with pytest.raises(KirakException) as exc_info:
            await _pinecone(max_retries=2).list_indexes()
        assert len(srv.requests) == 3
        assert (exc_info.value.code, exc_info.value.status_code) == ("VECTOR_STORE_ERROR", 502)
        assert "try later" in exc_info.value.details["reason"]


class TestThroughTheModule:
    async def test_text_upsert_and_search_end_to_end(self, server, monkeypatch):
        monkeypatch.setenv("KIRAK_VECTOR_STORE_PINE_API_KEY", "pc-env")
        fake = _FakePinecone()

        def route(request):
            if request.url.host == "localhost":  # Ollama
                texts = json.loads(request.content)["input"]
                return httpx.Response(200, json={"embeddings": [[float(len(t)), 0.0, 0.0] for t in texts]})
            return fake(request)

        srv = server(route)
        manifest = VectorManifest(
            store={"default_provider": "pine", "providers": {"pine": {"type": "pinecone"}}},
            embedding={"default_provider": "local",
                       "providers": {"local": {"type": "ollama", "model": "nomic-embed-text"}}},
        )
        module = Vector(kirak_instance=SimpleNamespace(manifest=SimpleNamespace(vector=manifest)))
        for provider_set in module.provider_sets():
            provider_set.validate()

        await module.create_index({"name": "docs", "dimensions": 3}, current_user=SYSTEM)
        await module.upsert({"index": "docs", "vectors": [{"id": "short", "text": "cat"},
                                                          {"id": "long", "text": "a long sentence"}]},
                            current_user=SYSTEM)
        result = await module.search({"index": "docs", "text": "dog", "top_k": 1}, current_user=USER)
        assert [m["id"] for m in result["data"]["matches"]] == ["short"]
        assert all(r.headers.get("api-key") == "pc-env" for r in srv.requests if r.url.host != "localhost")

        with pytest.raises(KirakException) as exc_info:
            await module.search({"index": "docs", "vector": [1, 2]}, current_user=USER)
        assert exc_info.value.code == "VECTOR_DIMENSION_MISMATCH"

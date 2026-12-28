# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Module operations -- access rules, validation, auto-embedding, dimension checks, hooks."""
import math
from types import SimpleNamespace

import pytest

from kirak.core.exceptions import KirakException
from kirak.core.manifest import VectorManifest
from kirak.vector import Vector
from kirak.vector.providers import EmbeddingProvider, VectorStoreProvider

DIMS = 3
SYSTEM = {"role": "system", "user_id": None}
ADMIN = {"role": "admin", "user_id": "1"}
USER = {"role": "user", "user_id": "42"}
GUEST = {"role": "guest"}


class _MemoryStore(VectorStoreProvider):
    TYPE_NAME = "memory"

    def __init__(self, config, vector=None):
        super().__init__(config, vector)
        self.indexes = {"docs": {"dimensions": DIMS, "metric": "cosine", "items": {}}}
        self.calls = []

    async def create_index(self, name, dimensions, metric="cosine", **kwargs):
        self.calls.append("create_index")
        self.indexes[name] = {"dimensions": dimensions, "metric": metric, "items": {}}
        return await self.describe_index(name)

    async def delete_index(self, name):
        self.calls.append("delete_index")
        self.indexes.pop(name)

    async def list_indexes(self):
        return [await self.describe_index(n) for n in self.indexes]

    async def describe_index(self, name):
        self.calls.append("describe_index")
        if name not in self.indexes:
            raise KirakException("no such index", code="VECTOR_INDEX_NOT_FOUND", status_code=404)
        idx = self.indexes[name]
        return {"name": name, "dimensions": idx["dimensions"], "metric": idx["metric"]}

    async def upsert(self, index, vectors, namespace=None):
        self.calls.append("upsert")
        for v in vectors:
            self.indexes[index]["items"][(namespace, v["id"])] = v
        return {"upserted": len(vectors)}

    async def delete(self, index, ids=None, filter=None, namespace=None):
        self.calls.append(("delete", ids, filter))
        return {"deleted": len(ids or [])}

    async def fetch(self, index, ids, namespace=None):
        items = self.indexes[index]["items"]
        return [items[(namespace, i)] for i in ids if (namespace, i) in items]

    async def query(self, index, vector, top_k=10, filter=None, namespace=None):
        self.calls.append(("query", vector, top_k, filter))
        items = [v for (ns, _), v in self.indexes[index]["items"].items() if ns == namespace]
        scored = sorted(items, key=lambda v: math.dist(v["values"], vector))
        return [{"id": v["id"], "score": -math.dist(v["values"], vector), "metadata": v["metadata"]}
                for v in scored[:top_k]]


class _BrokenStore(_MemoryStore):
    TYPE_NAME = "broken"

    async def query(self, *args, **kwargs):
        raise RuntimeError("connection reset")


class _WordEmbedding(EmbeddingProvider):
    """Deterministic 3-d embedding: (length, vowels, spaces). Query embeddings are tagged via calls."""

    TYPE_NAME = "words"

    def __init__(self, config, vector=None):
        super().__init__(config, vector)
        self.calls = []

    @staticmethod
    def _vec(text):
        return [float(len(text)), float(sum(c in "aeiou" for c in text)), float(text.count(" "))]

    async def embed_query(self, text):
        self.calls.append(("query", text))
        return self._vec(text)

    async def embed_documents(self, texts):
        self.calls.append(("documents", list(texts)))
        return [self._vec(t) for t in texts]


class _ShortEmbedding(_WordEmbedding):
    TYPE_NAME = "short"

    async def embed_documents(self, texts):
        return [[1.0, 2.0] for _ in texts[:-1]]  # one short: wrong count and wrong size


STORE = {"default_provider": "mem", "providers": {"mem": {"type": "memory"}, "broken": {"type": "broken"}}}
EMBEDDING = {"default_provider": "words", "providers": {"words": {"type": "words"}, "short": {"type": "short"}}}


def _vector(store=STORE, embedding=EMBEDDING):
    manifest = VectorManifest(store=store or {}, embedding=embedding or {})
    module = Vector(kirak_instance=SimpleNamespace(manifest=SimpleNamespace(vector=manifest)))
    module.register_provider("store", "memory", _MemoryStore)
    module.register_provider("store", "broken", _BrokenStore)
    module.register_provider("embedding", "words", _WordEmbedding)
    module.register_provider("embedding", "short", _ShortEmbedding)
    return module


async def _error(coro):
    with pytest.raises(KirakException) as exc_info:
        await coro
    return exc_info.value


class TestAccess:
    @pytest.mark.parametrize("op, params", [
        ("create_index", {"name": "x", "dimensions": 3}),
        ("delete_index", {"name": "docs"}),
        ("upsert", {"index": "docs", "vectors": [{"id": "a", "values": [1, 2, 3]}]}),
        ("delete", {"index": "docs", "ids": ["a"]}),
    ])
    async def test_writes_refuse_a_regular_user(self, op, params):
        err = await _error(getattr(_vector(), op)(params, current_user=USER))
        assert (err.code, err.status_code) == ("PERMISSION_DENIED", 403)

    @pytest.mark.parametrize("op, params", [
        ("list_indexes", {}),
        ("describe_index", {"name": "docs"}),
        ("fetch", {"index": "docs", "ids": ["a"]}),
        ("search", {"index": "docs", "vector": [1, 2, 3]}),
        ("embed", {"text": "hello"}),
        ("embed_batch", {"texts": ["hello"]}),
    ])
    async def test_reads_allow_a_regular_user(self, op, params):
        result = await getattr(_vector(), op)(params, current_user=USER)
        assert result["status"] == "success"

    @pytest.mark.parametrize("op, params", [
        ("search", {"index": "docs", "vector": [1, 2, 3]}),
        ("list_indexes", {}),
        ("upsert", {"index": "docs", "vectors": [{"id": "a", "values": [1, 2, 3]}]}),
    ])
    async def test_guest_refused(self, op, params):
        err = await _error(getattr(_vector(), op)(params, current_user=GUEST))
        assert (err.code, err.status_code) == ("AUTHENTICATION_ERROR", 401)

    @pytest.mark.parametrize("user", [SYSTEM, ADMIN])
    async def test_privileged_roles_may_write(self, user):
        result = await _vector().create_index({"name": "x", "dimensions": 3}, current_user=user)
        assert result["data"] == {"name": "x", "dimensions": 3, "metric": "cosine"}


class TestValidation:
    # VALIDATION_ERROR: the catalog spec check (OPS-VAL) catches it before the module's own checks.
    @pytest.mark.parametrize("params, code, field", [
        ({"name": "x", "dimensions": 0}, "INVALID_PARAMS", "dimensions"),
        ({"name": "x", "dimensions": True}, "VALIDATION_ERROR", "dimensions"),
        ({"name": "x", "dimensions": 3, "metric": "manhattan"}, "VALIDATION_ERROR", "metric"),
        ({"dimensions": 3}, "VALIDATION_ERROR", "name"),
    ])
    async def test_create_index(self, params, code, field):
        err = await _error(_vector().create_index(params, current_user=SYSTEM))
        assert (err.code, err.details["field"]) == (code, field)

    @pytest.mark.parametrize("vectors, field", [
        ([], "vectors"),
        ([{"values": [1, 2, 3]}], "vectors[0].id"),
        ([{"id": "a"}], "vectors[0]"),
        ([{"id": "a", "values": [1, 2, 3], "text": "hi"}], "vectors[0]"),
        ([{"id": "a", "values": ["1", 2, 3]}], "vectors[0].values"),
        ([{"id": "a", "text": ""}], "vectors[0].text"),
        ([{"id": "a", "values": [1, 2, 3], "metadata": "x"}], "vectors[0].metadata"),
    ])
    async def test_upsert_items(self, vectors, field):
        err = await _error(_vector().upsert({"index": "docs", "vectors": vectors}, current_user=SYSTEM))
        assert (err.code, err.details["field"]) == ("INVALID_PARAMS", field)

    async def test_missing_params(self):
        err = await _error(_vector().search(None, current_user=USER))
        assert (err.code, err.status_code) == ("MISSING_PARAMS", 400)

    @pytest.mark.parametrize("extra", [{}, {"filter": {}}, {"ids": ["a"], "filter": {"k": 1}}])
    async def test_delete_needs_exactly_one_of_ids_or_filter(self, extra):
        module = _vector()
        err = await _error(module.delete({"index": "docs", **extra}, current_user=SYSTEM))
        assert err.code == "INVALID_PARAMS"
        assert module._get_store_provider().calls == []

    @pytest.mark.parametrize("params, code, field", [
        ({"index": "docs"}, "INVALID_PARAMS", "vector"),
        ({"index": "docs", "vector": [1, 2, 3], "text": "hi"}, "INVALID_PARAMS", "vector"),
        ({"index": "docs", "vector": []}, "INVALID_PARAMS", "vector"),
        ({"index": "docs", "vector": [1, 2, 3], "top_k": 0}, "INVALID_PARAMS", "top_k"),
        ({"index": "docs", "vector": [1, 2, 3], "filter": "x"}, "VALIDATION_ERROR", "filter"),  # OPS-VAL
    ])
    async def test_search(self, params, code, field):
        err = await _error(_vector().search(params, current_user=USER))
        assert (err.code, err.details["field"]) == (code, field)


class TestUpsertAndSearch:
    async def test_text_items_are_embedded_in_one_batch(self):
        module = _vector()
        result = await module.upsert({"index": "docs", "vectors": [
            {"id": "a", "text": "cat", "metadata": {"k": 1}},
            {"id": "b", "values": [9, 9, 9]},
            {"id": "c", "text": "a dog"},
        ]}, current_user=SYSTEM)
        assert result["data"] == {"upserted": 3}
        assert module._get_embedding_provider().calls == [("documents", ["cat", "a dog"])]
        items = module._get_store_provider().indexes["docs"]["items"]
        assert items[(None, "a")] == {"id": "a", "values": [3.0, 1.0, 0.0], "metadata": {"k": 1}}
        assert items[(None, "b")]["values"] == [9, 9, 9]
        assert items[(None, "c")]["values"] == [5.0, 2.0, 1.0]

    async def test_search_by_text_uses_embed_query(self):
        module = _vector()
        await module.upsert({"index": "docs", "vectors": [
            {"id": "a", "text": "cat"}, {"id": "b", "text": "a much longer sentence"},
        ]}, current_user=SYSTEM)
        result = await module.search({"index": "docs", "text": "bat", "top_k": 1}, current_user=USER)
        assert [m["id"] for m in result["data"]["matches"]] == ["a"]
        assert module._get_embedding_provider().calls[-1] == ("query", "bat")

    async def test_search_passes_filter_top_k_and_namespace(self):
        module = _vector()
        await module.upsert({"index": "docs", "namespace": "t1",
                             "vectors": [{"id": "a", "values": [1, 1, 1]}]}, current_user=SYSTEM)
        result = await module.search({"index": "docs", "vector": [1, 1, 1], "namespace": "t1",
                                      "top_k": 5, "filter": {"k": 1}}, current_user=USER)
        assert [m["id"] for m in result["data"]["matches"]] == ["a"]
        assert module._get_store_provider().calls[-1] == ("query", [1, 1, 1], 5, {"k": 1})

    async def test_vectors_only_without_an_embedding_provider(self):
        module = _vector(embedding=None)
        await module.upsert({"index": "docs", "vectors": [{"id": "a", "values": [1, 2, 3]}]}, current_user=SYSTEM)
        err = await _error(module.search({"index": "docs", "text": "hi"}, current_user=USER))
        assert err.code == "PROVIDER_NOT_CONFIGURED"

    async def test_fetch_and_delete(self):
        module = _vector()
        await module.upsert({"index": "docs", "vectors": [{"id": "a", "values": [1, 2, 3]}]}, current_user=SYSTEM)
        fetched = await module.fetch({"index": "docs", "ids": ["a", "missing"]}, current_user=USER)
        assert [v["id"] for v in fetched["data"]["vectors"]] == ["a"]
        deleted = await module.delete({"index": "docs", "filter": {"k": 1}}, current_user=SYSTEM)
        assert deleted["data"] == {"deleted": 0}


class TestDimensionCheck:
    async def test_upsert_mismatch_rejected_before_the_store_call(self):
        module = _vector()
        err = await _error(module.upsert({"index": "docs", "vectors": [{"id": "a", "values": [1, 2]}]},
                                         current_user=SYSTEM))
        assert (err.code, err.status_code) == ("VECTOR_DIMENSION_MISMATCH", 400)
        assert err.details == {"index": "docs", "expected": 3, "actual": 2}
        assert "upsert" not in module._get_store_provider().calls

    async def test_search_mismatch_rejected(self):
        err = await _error(_vector().search({"index": "docs", "vector": [1, 2, 3, 4]}, current_user=USER))
        assert err.code == "VECTOR_DIMENSION_MISMATCH"

    async def test_dimension_is_cached_per_index(self):
        module = _vector()
        for _ in range(3):
            await module.search({"index": "docs", "vector": [1, 2, 3]}, current_user=USER)
        assert module._get_store_provider().calls.count("describe_index") == 1

    async def test_recreating_an_index_clears_the_cache(self):
        module = _vector()
        await module.search({"index": "docs", "vector": [1, 2, 3]}, current_user=USER)
        await module.delete_index({"name": "docs"}, current_user=SYSTEM)
        await module.create_index({"name": "docs", "dimensions": 2}, current_user=SYSTEM)
        result = await module.search({"index": "docs", "vector": [1, 2]}, current_user=USER)
        assert result["data"] == {"matches": []}

    async def test_unknown_index_error_passes_through(self):
        err = await _error(_vector().search({"index": "nope", "vector": [1, 2, 3]}, current_user=USER))
        assert (err.code, err.status_code) == ("VECTOR_INDEX_NOT_FOUND", 404)


class TestProviderErrors:
    async def test_unexpected_store_error_is_wrapped(self):
        err = await _error(_vector().search({"index": "docs", "vector": [1, 2, 3], "provider": "broken"},
                                            current_user=USER))
        assert (err.code, err.status_code) == ("VECTOR_STORE_ERROR", 500)

    async def test_bad_embedding_result_rejected(self):
        err = await _error(_vector().embed_batch({"texts": ["a", "b"], "provider": "short"}, current_user=USER))
        assert (err.code, err.status_code) == ("EMBEDDING_ERROR", 500)

    async def test_embed_results(self):
        module = _vector()
        single = await module.embed({"text": "hi you"}, current_user=USER)
        assert single["data"] == {"embedding": [6.0, 3.0, 1.0], "dimensions": 3}
        batch = await module.embed_batch({"texts": ["a", "bb"]}, current_user=USER)
        assert batch["data"] == {"embeddings": [[1.0, 1.0, 0.0], [2.0, 0.0, 0.0]], "dimensions": 3}


class TestHooks:
    async def test_before_search_can_scope_the_query(self):
        module = _vector()

        @module.hook("before_search")
        def _force_tenant(params):
            return dict(params, filter={"tenant": "t1"})

        await module.search({"index": "docs", "vector": [1, 2, 3]}, current_user=USER)
        assert module._get_store_provider().calls[-1][3] == {"tenant": "t1"}

    async def test_after_upsert_sees_the_result(self):
        module = _vector()
        seen = []

        @module.hook("after_upsert")
        def _record(result):
            seen.append(result["data"])

        await module.upsert({"index": "docs", "vectors": [{"id": "a", "values": [1, 2, 3]}]}, current_user=SYSTEM)
        assert seen == [{"upserted": 1}]


class TestNativeTool:
    def _ctx(self, current_user, kirak_ns):
        """Build a minimal RunContext-like object for make_native_tool calls."""
        from kirak.ai.deps import KirakDeps
        from types import SimpleNamespace
        deps = KirakDeps(current_user=current_user, kirak=kirak_ns)
        return SimpleNamespace(deps=deps)

    async def test_vector_search_resolves_and_runs_as_the_caller(self):
        from kirak.ai.native_tools import make_native_tool
        from kirak.core.tool_declarations import ToolDeclaration

        module = _vector()
        await module.upsert({"index": "docs", "vectors": [{"id": "a", "text": "cat"}]}, current_user=SYSTEM)
        fn, _ = make_native_tool(ToolDeclaration(name="vector_search", operation="vector.search"), {})
        kirak_ns = SimpleNamespace(vector=module)
        result = await fn(self._ctx(USER, kirak_ns), index="docs", text="cat", top_k=1)
        assert result["data"]["matches"][0]["id"] == "a"

    async def test_native_write_refused_for_a_regular_user(self):
        from kirak.ai.native_tools import make_native_tool
        from kirak.core.tool_declarations import ToolDeclaration

        fn, _ = make_native_tool(ToolDeclaration(name="vector_upsert", operation="vector.upsert"), {})
        module = _vector()
        kirak_ns = SimpleNamespace(vector=module)
        # The refusal is a tool result the model reads, not an exception ending the run.
        result = await fn(self._ctx(USER, kirak_ns), index="docs", vectors=[{"id": "a", "values": [1, 2, 3]}])
        assert (result["status"], result["error"], result["statusCode"]) == ("error", "PERMISSION_DENIED", 403)
        fetched = await module.fetch({"index": "docs", "ids": ["a"]}, current_user=USER)
        assert fetched["data"]["vectors"] == []


async def test_an_unexpected_provider_error_has_the_fixed_message():
    """An exception from a provider that Kirak does not map answered 500 with its own text,
    which could carry SDK or internal details. It is now the fixed "Unexpected provider error"."""
    from unittest.mock import MagicMock
    from kirak.core.exceptions import KirakException
    from kirak.vector.operations._common import call_provider

    async def failing():
        raise RuntimeError("index secret-index-42 at https://internal.example/v1 refused key sk-abc")

    with pytest.raises(KirakException) as exc:
        await call_provider(MagicMock(), "VECTOR_ERROR", failing())
    assert (exc.value.code, exc.value.status_code) == ("VECTOR_ERROR", 500)
    assert exc.value.message == "Unexpected provider error"
    assert exc.value.details == {"kind": "unexpected"}

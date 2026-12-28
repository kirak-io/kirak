# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The vector examples must load and actually work."""
import re
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart

from kirak.ai.agent_loader import load_agents
from kirak.ai.ai import AI
from kirak.ai.kirak_agent import KirakAgent
from kirak.core.exceptions import KirakException
from kirak.core.manifest import AIManifest, VectorManifest
from kirak.core.providers import assert_provider_conforms
from kirak.vector import Vector
from kirak.vector.providers.base import VectorStoreProvider
from tests.test_vector.test_agent_tool import ScriptedModel
from tests.test_vector.test_operations import SYSTEM, USER, _vector

from .test_custom_provider_examples import EXAMPLES, _load


class TestRagExample:
    async def _setup(self, model=None):
        """Set up vector data and pre-load agents. model overrides the defn model if given."""
        import dataclasses
        module = _load("vector_rag.py")
        vector = _vector()
        await vector.create_index({"name": module.INDEX, "dimensions": 3}, current_user=SYSTEM)
        await vector.upsert({"index": module.INDEX, "vectors": [
            {"id": "faq-1", "text": "cat", "metadata": {"source": "faq", "text": "Refunds take five days."}},
            {"id": "faq-2", "text": "a much longer sentence", "metadata": {"source": "policy", "text": "Other."}},
        ]}, current_user=SYSTEM)
        kirak_ns = SimpleNamespace(vector=vector, manifest=SimpleNamespace(ai=AIManifest()))
        ai = AI(kirak_instance=kirak_ns)
        # Pre-load agent definitions so on_kirak_ready can register application tools on them.
        for defn in load_agents(str(EXAMPLES / "agents")):
            if model is not None:
                defn = dataclasses.replace(defn, model=model, require_tool_use=False)
            ai._kirak_agents[defn.name] = KirakAgent(defn, kirak_ns)
        # kirak.agent(name) delegates to kirak.ai.agent(name), as Kirak.agent() does
        await module.on_kirak_ready(SimpleNamespace(vector=vector, ai=ai, agent=ai.agent))
        return module, ai

    async def test_agent_file_runs_with_a_named_typed_tool(self):
        seen = {}

        def respond(messages, info):
            returns = [p for m in messages for p in getattr(m, "parts", []) if isinstance(p, ToolReturnPart)]
            if not returns:
                seen["tool"] = next(t for t in info.function_tools if t.name == "search_knowledge_base")
                return ModelResponse(parts=[ToolCallPart("search_knowledge_base", {"question": "bat", "top_k": 1})])
            return ModelResponse(parts=[TextPart(returns[-1].content[0]["text"])])

        module, ai = await self._setup(model=ScriptedModel(respond))

        # Over HTTP the caller is resolved from the request by the auth dependency, for the agent
        # run and for the tool's own kirak.vector.search() call alike; stand in for it here.
        def auth_dependency(auth):
            async def resolve(model_name=None, request=None):
                return USER
            return resolve

        with patch("kirak.auth.operations.get_current_user.get_auth_dependency", auth_dependency):
            result = await ai.run_agent({"agent": "knowledge-base", "prompt": "Refunds?"})
        assert result["data"]["output"] == "Refunds take five days."
        # The model sees the function's own name and a schema built from its signature.
        assert seen["tool"].name == "search_knowledge_base"
        assert set(seen["tool"].parameters_json_schema["properties"]) == {"question", "top_k"}


class TestAsShipped:
    """The files run as shipped."""

    @pytest.mark.parametrize("name", ["vector_rag.py", "custom_vector_provider.py", "document_ingestion_recipe.py"])
    def test_main_serves_this_file(self, name):
        source = (EXAMPLES / name).read_text(encoding="utf-8")
        assert re.findall(r'uvicorn\.run\("([^:"]+):app"', source) == [name[:-3]]

    def test_agent_file_uses_the_pinned_python_tool(self):
        # A native vector.search tool lets the model pick the index (it made one up, 404).
        defn = next(a for a in load_agents(str(EXAMPLES / "agents")) if a.name == "knowledge-base")
        assert not defn.tools
        assert "search_knowledge_base" in defn.instructions


class TestCustomStoreExample:
    def _module_and_vector(self):
        module = _load("custom_vector_provider.py")
        manifest = VectorManifest(store={"default_provider": "dev", "providers": {"dev": {"type": "memory"}}})
        vector = Vector(kirak_instance=SimpleNamespace(manifest=SimpleNamespace(vector=manifest)))
        return module, vector

    def test_provider_conforms(self):
        assert_provider_conforms(_load("custom_vector_provider.py").MemoryVectorStore, VectorStoreProvider)

    async def test_works_through_the_vector_module(self):
        module, vector = self._module_and_vector()
        await module.on_kirak_ready(SimpleNamespace(vector=vector))
        for provider_set in vector.provider_sets():
            provider_set.validate()
        vector.validate_startup()

        await vector.create_index({"name": "docs", "dimensions": 2}, current_user=SYSTEM)
        await vector.upsert({"index": "docs", "vectors": [
            {"id": "x", "values": [1, 0], "metadata": {"k": "a"}},
            {"id": "y", "values": [0, 1], "metadata": {"k": "b"}},
        ]}, current_user=SYSTEM)
        result = await vector.search({"index": "docs", "vector": [0.9, 0.1], "top_k": 1}, current_user=USER)
        assert [m["id"] for m in result["data"]["matches"]] == ["x"]

        await vector.delete({"index": "docs", "filter": {"k": "a"}}, current_user=SYSTEM)
        fetched = await vector.fetch({"index": "docs", "ids": ["x", "y"]}, current_user=USER)
        assert [v["id"] for v in fetched["data"]["vectors"]] == ["y"]

        with pytest.raises(KirakException) as exc_info:
            await vector.search({"index": "docs", "vector": [1, 0, 0]}, current_user=USER)
        assert exc_info.value.code == "VECTOR_DIMENSION_MISMATCH"

    async def test_unknown_index_and_duplicate(self):
        module, vector = self._module_and_vector()
        await module.on_kirak_ready(SimpleNamespace(vector=vector))
        with pytest.raises(KirakException) as exc_info:
            await vector.describe_index({"name": "nope"}, current_user=USER)
        assert exc_info.value.code == "VECTOR_INDEX_NOT_FOUND"
        await vector.create_index({"name": "docs", "dimensions": 2}, current_user=SYSTEM)
        with pytest.raises(KirakException) as exc_info:
            await vector.create_index({"name": "docs", "dimensions": 2}, current_user=SYSTEM)
        assert exc_info.value.code == "VECTOR_INDEX_EXISTS"


class TestIngestionRecipe:
    def test_chunks_cover_the_text_with_overlap(self):
        module = _load("document_ingestion_recipe.py")
        text = " ".join(f"word{i}" for i in range(400))
        chunks = module.chunk_text(text, size=200, overlap=50)
        assert len(chunks) > 1
        assert all(len(c) <= 200 for c in chunks)
        assert chunks[0].startswith("word0") and chunks[-1].endswith("word399")
        # Consecutive chunks share text, so a sentence cut at a boundary is still found whole.
        assert all(a.split()[-1] in b for a, b in zip(chunks, chunks[1:]))

    def test_short_and_empty_text(self):
        module = _load("document_ingestion_recipe.py")
        assert module.chunk_text("short") == ["short"]
        assert module.chunk_text("") == []

    async def test_ingest_upserts_chunks_in_batches(self, monkeypatch, tmp_path):
        module = _load("document_ingestion_recipe.py")
        monkeypatch.setattr(module, "extract_text", lambda path: " ".join(f"w{i}" for i in range(300)))
        monkeypatch.setattr(module, "UPSERT_BATCH", 2)
        calls = []

        async def upsert(params):
            calls.append(params)
            return {"data": {"upserted": len(params["vectors"])}}

        result = await module.ingest(SimpleNamespace(upsert=upsert), tmp_path / "handbook.pdf", source="handbook")
        vectors = [v for call in calls for v in call["vectors"]]
        assert result == {"source": "handbook", "chunks": len(vectors)}
        assert all(len(call["vectors"]) <= 2 for call in calls)
        assert [v["id"] for v in vectors] == [f"handbook-{i}" for i in range(len(vectors))]
        assert vectors[0]["metadata"] == {"source": "handbook", "chunk": 0, "text": vectors[0]["text"]}
        assert {call["index"] for call in calls} == {module.INDEX}

    def test_example_agent_files_all_load(self):
        # The loader reads every file in agents/, so one invalid file breaks them all.
        assert {a.name for a in load_agents(str(EXAMPLES / "agents"))} == {"customer-support", "knowledge-base"}

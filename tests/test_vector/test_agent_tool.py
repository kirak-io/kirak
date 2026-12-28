# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
An agent whose JSON definition lists {"vector_search": {"operation": "vector.search"}} retrieves upserted
vectors through a real AI-module agent run. The model is pydantic-ai's FunctionModel, scripted
to call the tool and then answer with what it returned.
"""
import json
from types import SimpleNamespace

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel

from kirak.ai.agent_loader import load_agents
from kirak.ai.ai import AI
from kirak.ai.kirak_agent import KirakAgent
from kirak.core.context import reset_user_context, set_user_context
from kirak.core.manifest import AIManifest

from .test_operations import SYSTEM, USER, _vector

REF = "vector.search"
TOOL_NAME = "vector_search"  # what the model sees: provider tool names cannot contain dots
PARAMS = {"top_k": {"minimum": 1, "maximum": 20}}  # narrows the catalog schema


class ScriptedModel(FunctionModel):
    """FunctionModel adapted to the AI module, which expects a "provider:model" string: it looks the
    model up in a dict (needs a hash) and checks its provider prefix (needs startswith)."""

    __hash__ = object.__hash__

    def startswith(self, prefix):
        return False


def _scripted_model(seen, tool_args):
    """First turn: call the tool. Second turn: answer with the ids the tool returned."""

    def respond(messages, info):
        returns = [p for m in messages for p in getattr(m, "parts", []) if isinstance(p, ToolReturnPart)]
        if not returns:
            seen.append(info.function_tools[0])
            return ModelResponse(parts=[ToolCallPart(TOOL_NAME, tool_args)])
        result = returns[-1].content
        ids = [m["id"] for m in result["data"]["matches"]]
        return ModelResponse(parts=[TextPart(f"found: {','.join(ids)}")])

    return ScriptedModel(respond)


async def test_agent_retrieves_through_the_vector_search_tool(tmp_path):
    import dataclasses
    vector = _vector()
    await vector.upsert({"index": "docs", "vectors": [
        {"id": "cat-doc", "text": "cat", "metadata": {"title": "Cats"}},
        {"id": "long-doc", "text": "a much longer sentence about dogs"},
    ]}, current_user=SYSTEM)

    (tmp_path / "librarian.json").write_text(json.dumps({
        "name": "librarian",
        "model": "openai:gpt-4o",
        "instructions": "Answer from the knowledge base.",
        "tools": {TOOL_NAME: {"operation": REF, "params": PARAMS}},
    }), encoding="utf-8")

    kirak = SimpleNamespace(vector=vector, manifest=SimpleNamespace(ai=AIManifest()))
    ai = AI(kirak_instance=kirak)
    seen = []
    for defn in load_agents(str(tmp_path)):
        # Use the scripted model at construction time; model in run_agent is now ignored.
        test_defn = dataclasses.replace(defn, model=_scripted_model(seen, {"index": "docs", "text": "cat"}))
        ai._kirak_agents[defn.name] = KirakAgent(test_defn, kirak)

    token = set_user_context(USER)
    try:
        # top_k is left out, as a model may do with an optional parameter: the search default applies.
        result = await ai.run_agent({"agent": "librarian", "prompt": "What do we know about cats?"})
    finally:
        reset_user_context(token)

    [tool] = seen
    assert tool.name == TOOL_NAME
    # The input schema is the catalog's, with the declared params on top.
    assert set(tool.parameters_json_schema["properties"]) >= {"index", "text", "top_k", "filter"}
    assert tool.parameters_json_schema["required"] == ["index"]
    top_k = tool.parameters_json_schema["properties"]["top_k"]
    assert (top_k["type"], top_k["minimum"], top_k["maximum"]) == ("integer", 1, 20)
    assert result["data"]["output"] == "found: cat-doc,long-doc"
    # The search ran as the calling user, through the module (text embedded with embed_query).
    assert vector._get_embedding_provider().calls[-1] == ("query", "cat")

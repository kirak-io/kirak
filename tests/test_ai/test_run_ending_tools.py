# SPDX-License-Identifier: Apache-2.0
"""KirakAgent.tool(ends_run=True): a call to the tool ends the run with no further model request,
its return value is the output, and the trace records it as a tool_call / tool_result pair."""

import pytest
from pydantic_ai import ModelRetry, RunContext
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from kirak.ai.agent_definition import AgentDefinition
from kirak.ai.deps import KirakDeps
from kirak.ai.kirak_agent import KirakAgent


def _agent() -> KirakAgent:
    defn = AgentDefinition(name="asker", description="", model="test", instructions="",
                           tools=[], input_schema={}, output_schema=None)
    return KirakAgent(defn, kirak_instance=None, compaction_token_threshold=None)


async def ask_user(ctx: RunContext[KirakDeps], question: str) -> dict:
    """Ask the user a question and end the turn."""
    if not question.endswith("?"):
        raise ModelRetry("A question must end with '?'.")
    return {"asked": question}


def _model(calls: list, questions: list):
    """Replies with a short text and an ask_user call, one question per request."""
    def respond(messages, info):
        calls.append(len(messages))
        question = questions[min(len(calls), len(questions)) - 1]
        return ModelResponse(parts=[TextPart(content="One thing first."),
                                    ToolCallPart(tool_name="ask_user", args={"question": question})])
    return FunctionModel(respond)


def _deps() -> KirakDeps:
    return KirakDeps(current_user={}, kirak=None)


async def test_a_run_ending_tool_ends_the_run_after_one_request():
    ka = _agent()
    ka.tool(ask_user, ends_run=True)
    calls = []
    with ka._agent.override(model=_model(calls, ["Who signs in?"])):
        result, trace_events = await ka.run("Build me an app", _deps())

    assert len(calls) == 1
    assert result.output == {"asked": "Who signs in?"}
    tool_events = [e for e in trace_events if e["type"] in ("tool_call", "tool_result")]
    assert [e["type"] for e in tool_events] == ["tool_call", "tool_result"]
    assert tool_events[0]["name"] == "ask_user"
    assert tool_events[0]["args"] == {"question": "Who signs in?"}
    assert tool_events[1]["status"] == "completed"
    assert any(getattr(p, "content", None) == "One thing first."
               for m in result.new_messages() for p in getattr(m, "parts", []))


async def test_model_retry_from_the_tool_asks_the_model_again():
    ka = _agent()
    ka.tool(ask_user, ends_run=True)
    calls = []
    with ka._agent.override(model=_model(calls, ["Who signs in", "Who signs in?"])):
        result, trace_events = await ka.run("Build me an app", _deps())

    assert len(calls) == 2
    assert result.output == {"asked": "Who signs in?"}
    results = [e["status"] for e in trace_events if e["type"] == "tool_result"]
    assert results == ["failed", "completed"]
    assert len([e for e in trace_events if e["type"] == "tool_call"]) == 2


async def test_without_run_ending_tools_the_output_is_text():
    ka = _agent()
    model = FunctionModel(lambda messages, info: ModelResponse(parts=[TextPart(content="Hello")]))
    with ka._agent.override(model=model):
        result, _ = await ka.run("Hi", _deps())
    assert result.output == "Hello"


def test_a_run_ending_tool_cannot_require_confirmation():
    from kirak.ai.exceptions import AIConfigurationError
    with pytest.raises(AIConfigurationError, match="cannot require confirmation"):
        _agent().tool(ask_user, ends_run=True, requires_confirmation=True)


def test_output_types_add_one_output_tool_per_run_ending_tool():
    from pydantic_ai import ToolOutput
    ka = _agent()
    ka.tool(ask_user, ends_run=True)
    ka.tool(ask_user, ends_run=True)  # a second registration is ignored, as for tools
    types = ka.output_types(str)
    assert types[0] is str
    assert len(types) == 2 and isinstance(types[1], ToolOutput) and types[1].name == "ask_user"


async def test_retries_let_the_model_correct_a_run_ending_call_more_than_once():
    from pydantic_ai.exceptions import UnexpectedModelBehavior
    questions = ["one", "two", "Three?"]

    with_default = _agent()
    with_default.tool(ask_user, ends_run=True)
    with with_default._agent.override(model=_model([], questions)):
        with pytest.raises(UnexpectedModelBehavior):
            await with_default.run("Build me an app", _deps())

    with_retries = _agent()
    with_retries.tool(ask_user, ends_run=True, retries=2)
    calls = []
    with with_retries._agent.override(model=_model(calls, questions)):
        result, _ = await with_retries.run("Build me an app", _deps())
    assert len(calls) == 3
    assert result.output == {"asked": "Three?"}


@pytest.mark.parametrize("require_tool_use, output", [(True, {"asked": "Who signs in?"}), (False, "All done.")])
async def test_require_tool_use_makes_the_model_call_a_run_ending_tool(require_tool_use, output):
    # Gemma answered a Studio review in text on 1 run in 4; with require_tool_use the run then
    # failed TOOL_NOT_USED. Now text is not an output: the model is asked again and calls the tool.
    ka = _agent()
    ka._defn.require_tool_use = require_tool_use
    ka.tool(ask_user, ends_run=True)
    seen = []

    def respond(messages, info):
        seen.append(info.allow_text_output)
        if len(seen) == 1:
            return ModelResponse(parts=[TextPart(content="All done.")])
        return ModelResponse(parts=[ToolCallPart(tool_name="ask_user", args={"question": "Who signs in?"})])

    with ka._agent.override(model=FunctionModel(respond)):
        result, _ = await ka.run("Review", _deps())
    assert result.output == output
    assert seen[0] is not require_tool_use

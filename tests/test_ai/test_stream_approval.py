"""A streamed agent run pauses for approval and a streamed resume continues it.

Before, a streamed run that reached a tool needing approval ended with a generic error (the
stream had no way to pause), and a resume could only answer one JSON body. Runs here use
pydantic-ai's TestModel, which calls every tool once and then answers with their results.
"""
import json
from decimal import Decimal

import pytest

from kirak.ai.router import _resume_run, _run_agent_stream
from tests.test_ai.test_ai import _collect_sse, make_ai_with_agent

USER = {"role": "user", "user_id": 1, "id": 1}


@pytest.fixture(autouse=True)
def _no_redis(monkeypatch):
    """Paused runs go to this process's memory: no Redis, no database."""
    from unittest.mock import AsyncMock
    monkeypatch.setattr("kirak.core.utils.redis_client.get_redis_client",
                        AsyncMock(side_effect=RuntimeError("no redis")))


def _agent_with_approval_tool():
    ai = make_ai_with_agent()
    ka = ai._kirak_agents["test-agent"]
    deleted = []

    def delete_row(row_id: int) -> str:
        deleted.append(row_id)
        return "deleted"

    ka.tool(delete_row, requires_confirmation=True)
    return ai, deleted


async def _drain(response):
    events = []
    async for chunk in response.body_iterator:
        text = chunk.decode() if isinstance(chunk, bytes) else chunk
        if text.startswith("data: "):
            events.append(json.loads(text[6:].strip()))
    return events


async def test_a_streamed_run_pauses_for_approval():
    ai, deleted = _agent_with_approval_tool()
    events = await _collect_sse(_run_agent_stream(ai, {"agent": "test-agent", "prompt": "go"}, USER))
    assert events[-1]["type"] == "approval_required"
    assert events[-1]["approval_id"]
    assert [c["tool_name"] for c in events[-1]["pending"]] == ["delete_row"]
    assert deleted == []  # nothing ran without approval


async def test_a_streamed_resume_continues_the_run():
    ai, deleted = _agent_with_approval_tool()
    paused = await _collect_sse(_run_agent_stream(ai, {"agent": "test-agent", "prompt": "go"}, USER))
    approval_id = paused[-1]["approval_id"]

    response = await _resume_run(ai, {"approval_id": approval_id, "approved": True, "stream": True},
                                 "test-agent", USER)
    assert response.media_type == "text/event-stream"
    events = await _drain(response)
    assert events[-1]["type"] == "done"
    assert any(e["type"] == "text_delta" and "deleted" in e["content"] for e in events)
    assert len(deleted) == 1


async def test_the_approval_continues_only_once():
    ai, deleted = _agent_with_approval_tool()
    paused = await _collect_sse(_run_agent_stream(ai, {"agent": "test-agent", "prompt": "go"}, USER))
    approval_id = paused[-1]["approval_id"]
    await _drain(await _resume_run(ai, {"approval_id": approval_id, "approved": True, "stream": True},
                                   "test-agent", USER))

    from kirak.core.exceptions import KirakException
    with pytest.raises(KirakException) as exc:
        await _resume_run(ai, {"approval_id": approval_id, "approved": True, "stream": True}, "test-agent", USER)
    assert exc.value.code == "APPROVAL_NOT_FOUND"
    assert len(deleted) == 1


async def test_a_declined_streamed_resume_is_cancelled():
    ai, deleted = _agent_with_approval_tool()
    paused = await _collect_sse(_run_agent_stream(ai, {"agent": "test-agent", "prompt": "go"}, USER))
    response = await _resume_run(ai, {"approval_id": paused[-1]["approval_id"], "approved": False, "stream": True},
                                 "test-agent", USER)
    assert json.loads(response.body)["data"]["status"] == "cancelled"
    assert deleted == []


async def test_a_resumed_run_can_pause_again():
    """A resumed run's params hold the decisions and the restored history, which are not JSON:
    pause_run leaves them out, as the resume passes them again."""
    from pydantic_ai import DeferredToolResults
    from pydantic_ai.messages import ModelRequest, ToolCallPart, UserPromptPart
    from kirak.ai.agent_loop import _get_approval
    from kirak.ai.ai import pause_run

    ai = make_ai_with_agent()
    history = [ModelRequest(parts=[UserPromptPart(content="go")])]
    params = {"agent": "test-agent", "prompt": "go", "_deferred_tool_results": DeferredToolResults(approvals={"c1": True}),
              "_deferred_message_history": history}
    call = ToolCallPart(tool_name="delete_row", args={"row_id": 2}, tool_call_id="c2")
    approval_id = await pause_run(ai, params, "test-agent", "go", USER, None, False, history, [call], None)
    state = await _get_approval(None, approval_id)
    assert set(state["original_params"]) == {"agent", "prompt"}
    assert state["pending_approvals"][0]["tool_call_id"] == "c2"


@pytest.mark.parametrize("fields", [
    {"require_tool_use": True},
    {"goal_condition": "the answer names a city", "reviewer_model": "test"},
    {"quality_rubric": "Is it polite?", "reviewer_model": "test"},
])
def test_an_agent_with_checks_on_the_whole_output_cannot_stream(fields):
    """These judge the finished output, which a stream has already sent: refused, not skipped."""
    from kirak.ai.router import check_streamable
    from kirak.core.exceptions import KirakException
    ai = make_ai_with_agent(**fields)
    with pytest.raises(KirakException) as exc:
        check_streamable(ai._kirak_agents["test-agent"].defn)
    assert exc.value.code == "STREAM_NOT_SUPPORTED" and exc.value.status_code == 400


def test_the_routes_refuse_before_streaming(monkeypatch):
    from fastapi.testclient import TestClient
    from kirak.ai.router import get_router
    from kirak.kirak_instance import create_app
    from tests.test_ai.test_router import _sign_in

    ai = make_ai_with_agent(require_tool_use=True)
    ai.config.agents = []
    app = create_app(title="t")
    app.include_router(get_router(ai), prefix="/ai")
    _sign_in(monkeypatch, USER)
    client = TestClient(app, raise_server_exceptions=False)
    for path, body in [("/ai/agents/test-agent/run", {"prompt": "hi", "stream": True}),
                       ("/ai/agents/test-agent/resume", {"approval_id": "x", "approved": True, "stream": True})]:
        response = client.post(path, json=body)
        assert response.status_code == 400, path
        assert response.json()["error"] == "STREAM_NOT_SUPPORTED"


async def test_a_streamed_run_has_the_agents_budget(monkeypatch):
    import pydantic_ai
    seen = {}

    class Stream:
        async def stream_text(self, delta=False):
            yield "ok"

        async def get_output(self):
            return "ok"

        @property
        def usage(self):
            return None

        def all_messages(self):
            return []
        def new_messages(self):
            return []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

    def run_stream(self, *a, **kw):
        seen.update(kw)
        return Stream()

    monkeypatch.setattr(pydantic_ai.Agent, "run_stream", run_stream)
    ai = make_ai_with_agent(max_budget_usd=0.05)
    await _collect_sse(_run_agent_stream(ai, {"agent": "test-agent", "prompt": "hi"}, USER))
    assert seen["usage_limits"].cost_limit == Decimal("0.05")


class _RecordingModel:
    """A model that calls delete_row until it gets a tool result, then answers. requests holds the
    part types of the newest message of each request, so a test sees what a resume sent."""

    def __init__(self):
        self.requests = []

    def _answer(self, messages):
        parts = [type(part).__name__ for part in messages[-1].parts]
        self.requests.append(parts)
        return "ToolReturnPart" in parts

    def function(self, messages, info):
        from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
        if self._answer(messages):
            return ModelResponse(parts=[TextPart("deleted")])
        return ModelResponse(parts=[ToolCallPart("delete_row", {"row_id": 1}, tool_call_id="c1")])

    async def stream(self, messages, info):
        from pydantic_ai.models.function import DeltaToolCall
        if self._answer(messages):
            yield "deleted"
            return
        yield {0: DeltaToolCall(name="delete_row", json_args='{"row_id": 1}', tool_call_id="c1")}

    def model(self):
        from pydantic_ai.models.function import FunctionModel
        return FunctionModel(self.function, stream_function=self.stream)


@pytest.mark.parametrize("stream", [False, True])
async def test_a_resume_does_not_send_the_prompt_again(stream):
    """The resume passed the original prompt with the stored history and the decisions,
    so pydantic-ai sent it as a new user message after the tool result. The model saw the request
    twice and, on Gemini, sometimes called the tool again for a second approval."""
    ai, deleted = _agent_with_approval_tool()
    recorder = _RecordingModel()
    with ai._kirak_agents["test-agent"]._agent.override(model=recorder.model()):
        if stream:
            paused = await _collect_sse(_run_agent_stream(ai, {"agent": "test-agent", "prompt": "go"}, USER))
            approval_id = paused[-1]["approval_id"]
        else:
            from kirak.core.context import user_context
            with user_context(USER):
                paused = await ai.run_agent({"agent": "test-agent", "prompt": "go"})
            approval_id = paused["data"]["approval_id"]
        recorder.requests.clear()
        response = await _resume_run(ai, {"approval_id": approval_id, "approved": True, "stream": stream},
                                     "test-agent", USER)
        if stream:
            await _drain(response)

    assert recorder.requests == [["ToolReturnPart"]]
    assert deleted == [1]


async def test_a_resumed_goal_loop_sends_the_prompt_only_on_later_rounds(monkeypatch):
    """The first round of a resumed run continues the stored history; a goal loop's later rounds
    ask again with the prompt, as they do in any run."""
    from pydantic_ai import Agent, DeferredToolRequests, DeferredToolResults
    from unittest.mock import AsyncMock
    from kirak.ai import agent_loop

    recorder = _RecordingModel()
    agent = Agent(recorder.model(), output_type=[str, DeferredToolRequests])

    @agent.tool_plain(requires_approval=True)
    def delete_row(row_id: int) -> str:
        return "deleted"

    paused = await agent.run("go")
    monkeypatch.setattr(agent_loop, "_goal_met", AsyncMock(side_effect=[False, True]))
    recorder.requests.clear()
    await agent_loop._run_with_goal(
        agent, "go", {"goal_condition": "done", "max_iterations": 2, "reviewer_model": "test"}, None,
        message_history=paused.all_messages(), deferred_tool_results=DeferredToolResults(approvals={"c1": True}))

    assert recorder.requests[0] == ["ToolReturnPart"]
    assert "UserPromptPart" in recorder.requests[-1]

# SPDX-License-Identifier: Apache-2.0
"""RunRecord: the trace and per-response usage a run records, kept by the caller, so a failed run
still reports its tool calls and what it spent, and every run reports its thinking tokens and cost."""

from types import SimpleNamespace

import pytest
from pydantic_ai import RunContext
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RequestUsage

from kirak.ai.agent_loop import RunRecord
from kirak.ai.deps import KirakDeps
from tests.test_ai.test_agent_loop import make_ai_with_monitoring


def _response(input_tokens=1000, output_tokens=200, cache_read=0, details=None, price=None):
    usage = RequestUsage(input_tokens=input_tokens, output_tokens=output_tokens,
                         cache_read_tokens=cache_read, details=details or {})

    def cost():
        if price is None:
            raise LookupError("no price for this model")
        return price

    return SimpleNamespace(usage=usage, cost=cost)


_PRICE = SimpleNamespace(input_price=0.0003, output_price=0.0005, total_price=0.0008)


class TestRunRecord:
    def test_thinking_tokens_and_cost_from_each_response(self):
        record = RunRecord()
        record.add_response(_response(cache_read=400, details={"thoughts_tokens": 150}, price=_PRICE))
        usage = record.usage_dict()
        assert usage["requests"] == 1
        assert (usage["input_tokens"], usage["output_tokens"], usage["total_tokens"]) == (1000, 200, 1200)
        assert usage["cached_input_tokens"] == 400
        assert usage["thinking_tokens"] == 150
        assert usage["cost_usd"] == pytest.approx(0.0008)
        # Thinking is billed at the output rate: its share of the output price.
        assert usage["thinking_cost_usd"] == pytest.approx(0.0005 * 150 / 200)

    @pytest.mark.parametrize("key", ["thoughts_tokens", "reasoning_tokens", "thinking_tokens"])
    def test_each_provider_key_counts_as_thinking(self, key):
        record = RunRecord()
        record.add_response(_response(details={key: 40}, price=_PRICE))
        assert record.thinking_tokens == 40

    def test_unknown_price_keeps_tokens_and_leaves_cost_unknown(self):
        record = RunRecord()
        record.add_response(_response(details={"thoughts_tokens": 10}))
        usage = record.usage_dict()
        assert usage["input_tokens"] == 1000 and usage["thinking_tokens"] == 10
        assert usage["cost_usd"] is None and usage["thinking_cost_usd"] is None

    def test_usage_adds_up_over_responses(self):
        record = RunRecord()
        record.add_response(_response(details={"thoughts_tokens": 100}, price=_PRICE))
        record.add_response(_response(output_tokens=100, details={"thoughts_tokens": 50}, price=_PRICE))
        assert record.requests == 2
        assert record.thinking_tokens == 150
        assert record.cost_usd == pytest.approx(0.0016)
        assert record.thinking_cost_usd == pytest.approx(0.0005 * 100 / 200 + 0.0005 * 50 / 100)

    def test_no_completed_request_means_no_usage(self):
        assert RunRecord().usage_dict() is None


async def lookup(ctx: RunContext[KirakDeps], key: str) -> str:
    """Look a value up."""
    return f"value of {key}"


def _tool_then_fail(calls: list):
    """First request asks for a tool; the second fails, as a provider error or a cap would."""
    def respond(messages, info):
        calls.append(1)
        if len(calls) == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="lookup", args={"key": "plan"})],
                                 usage=RequestUsage(input_tokens=500, output_tokens=40,
                                                    details={"thoughts_tokens": 25}))
        raise RuntimeError("provider went away")
    return FunctionModel(respond)


async def test_a_failed_run_records_its_tool_calls_and_usage():
    ai, monitoring = make_ai_with_monitoring()
    ka = ai._kirak_agents["test-agent"]
    ka.tool(lookup)
    calls = []
    with ka._agent.override(model=_tool_then_fail(calls)):
        with pytest.raises(Exception):
            await ai.run_agent({"agent": "test-agent", "prompt": "hi"})

    assert len(calls) == 2
    run = monitoring.runs[-1]
    assert run["status"] == "failed"
    assert (run["input_tokens"], run["output_tokens"], run["turns"]) == (500, 40, 1)
    assert run["thinking_tokens"] == 25
    assert run["tool_call_count"] == 1
    assert [c["tool_name"] for c in monitoring.tool_calls] == ["lookup"]


async def test_a_completed_run_reports_thinking_in_its_usage():
    ai, monitoring = make_ai_with_monitoring()
    ka = ai._kirak_agents["test-agent"]
    model = FunctionModel(lambda messages, info: ModelResponse(
        parts=[TextPart(content="Done")],
        usage=RequestUsage(input_tokens=300, output_tokens=60, cache_read_tokens=100,
                           details={"reasoning_tokens": 45})))
    with ka._agent.override(model=model):
        response = await ai.run_agent({"agent": "test-agent", "prompt": "hi"})

    usage = response["data"]["usage"]
    assert usage["thinking_tokens"] == 45
    assert usage["cached_input_tokens"] == 100
    assert monitoring.runs[-1]["thinking_tokens"] == 45


async def refused_lookup(ctx: RunContext[KirakDeps], key: str) -> str:
    """Look a value up; the lookup is refused."""
    from kirak.core.exceptions import KirakException
    raise KirakException("refused", code="REFUSED", status_code=400)


async def test_a_run_ended_by_a_kirak_exception_is_recorded():
    from kirak.core.exceptions import KirakException
    ai, monitoring = make_ai_with_monitoring()
    ka = ai._kirak_agents["test-agent"]
    ka.tool(refused_lookup)
    model = FunctionModel(lambda messages, info: ModelResponse(
        parts=[ToolCallPart(tool_name="refused_lookup", args={"key": "plan"})],
        usage=RequestUsage(input_tokens=200, output_tokens=10)))
    with ka._agent.override(model=model):
        with pytest.raises(KirakException):
            await ai.run_agent({"agent": "test-agent", "prompt": "hi"})

    run = monitoring.runs[-1]
    assert (run["status"], run["error_code"]) == ("failed", "REFUSED")
    assert run["input_tokens"] == 200


async def test_a_streamed_run_prices_its_thinking(monkeypatch):
    """pydantic-ai hands a streamed response to the hooks only when the stream closes,
    so a done event built before that had no record and reported thinking_cost_usd as null."""
    from tests.test_ai.test_ai import _collect_sse
    from kirak.ai import agent_loop
    from kirak.ai.router import _run_agent_stream

    async def stream(messages, info):
        yield "Done"

    monkeypatch.setattr(agent_loop, "_thinking_tokens", lambda usage: 1 if usage.output_tokens else 0)
    monkeypatch.setattr(agent_loop, "_response_price", lambda response: _PRICE)
    ai, _ = make_ai_with_monitoring()
    ka = ai._kirak_agents["test-agent"]
    with ka._agent.override(model=FunctionModel(stream_function=stream)):
        events = await _collect_sse(_run_agent_stream(ai, {"agent": "test-agent", "prompt": "hi"},
                                                      {"role": "user", "user_id": 1, "id": 1}))

    usage = events[-1]["usage"]
    assert events[-1]["type"] == "done"
    assert usage["thinking_tokens"] == 1
    assert usage["thinking_cost_usd"] == pytest.approx(_PRICE.output_price / usage["output_tokens"])

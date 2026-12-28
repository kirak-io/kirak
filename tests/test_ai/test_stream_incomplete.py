# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A streamed run whose model stream is cut off is not reported as done.

pydantic-ai marks a streamed response 'incomplete' when its stream ends before the provider's
final event (Anthropic and Google set the state when the stream starts and clear it on that event).
Such an answer is cut off: the client gets an error, not 'done', the run is recorded as failed,
and the cut-off answer is not saved to the conversation.
"""
import json

import pytest

from kirak.ai.router import _run_agent_stream

from .test_ai import _recording, make_ai_with_agent


class _Store:
    """A conversation store that records what is saved."""

    def __init__(self):
        self.saved = []

    async def save(self, conversation_id, messages, ttl):
        self.saved.append(conversation_id)


def _events(chunks):
    return [json.loads(chunk[len("data: "):]) for chunk in chunks]


async def _run(ai):
    return _events([chunk async for chunk in _run_agent_stream(ai, {"agent": "test-agent", "prompt": "hi"})])


@pytest.fixture
def stream_agent(monkeypatch):
    """An agent on a FunctionModel that streams two pieces of text, with a conversation store."""
    from pydantic_ai.models.function import FunctionModel

    import kirak.ai.sessions as sessions

    async def answer(messages, info):
        yield "partial "
        yield "answer"

    store = _Store()

    async def open_conversation(*args, **kwargs):
        return "conv-1", store, None

    monkeypatch.setattr(sessions, "open_conversation", open_conversation)
    ai = make_ai_with_agent()
    runs = _recording(ai)
    with ai._kirak_agents["test-agent"]._agent.override(model=FunctionModel(stream_function=answer)):
        yield ai, runs, store


@pytest.fixture
def cut_off(monkeypatch):
    """Streams end without the provider's final event, as the Anthropic and Google adapters
    report one: the response state is set to 'incomplete' when the stream starts and never cleared."""
    from pydantic_ai.models.function import FunctionStreamedResponse

    events = FunctionStreamedResponse._get_event_iterator

    async def cut_off_events(self):
        self.state = "incomplete"
        async for event in events(self):
            yield event

    monkeypatch.setattr(FunctionStreamedResponse, "_get_event_iterator", cut_off_events)


async def test_a_complete_stream_ends_with_done_and_is_saved(stream_agent):
    ai, runs, store = stream_agent
    events = await _run(ai)
    assert events[-1]["type"] == "done"
    assert runs[0]["status"] == "completed"
    assert store.saved == ["conv-1"]


async def test_a_cut_off_stream_ends_with_an_error_not_done(stream_agent, cut_off):
    ai, _, _ = stream_agent
    events = await _run(ai)
    assert "".join(e["content"] for e in events if e["type"] == "text_delta") == "partial answer"
    assert events[-1]["type"] == "error"
    assert events[-1]["code"] == "STREAM_INCOMPLETE"
    assert not any(e["type"] == "done" for e in events)


async def test_a_cut_off_stream_is_recorded_as_failed_with_what_it_spent(stream_agent, cut_off):
    ai, runs, _ = stream_agent
    await _run(ai)
    assert len(runs) == 1
    assert runs[0]["status"] == "failed"
    assert runs[0]["error_code"] == "STREAM_INCOMPLETE"
    assert runs[0]["output_tokens"] > 0


async def test_a_cut_off_answer_is_not_saved_to_the_conversation(stream_agent, cut_off):
    ai, _, store = stream_agent
    await _run(ai)
    assert store.saved == []

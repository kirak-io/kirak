# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A client that leaves a streamed agent run stops it.

POST /ai/agents/{name}/run with stream: true answers with a StreamingResponse over
_run_agent_stream. Under uvicorn (ASGI spec 2.3) Starlette listens for http.disconnect while it
streams and cancels the stream when it comes, so the model request in flight is cancelled rather
than left running (and billing tokens and instance time) for nobody. The run is still recorded.
"""
import asyncio

import pytest
from starlette.responses import StreamingResponse

from kirak.ai.router import _run_agent_stream

from .test_ai import _recording, make_ai_with_agent

# How long the test waits for the response to finish after the disconnect: far below the time
# the fake model would hang for
STOP_WITHIN_SECONDS = 5


class SlowModel:
    """A stream_function: answers the first request with a tool call (one completed request,
    so there is usage to record), then streams one piece of text and hangs as a slow model would."""

    def __init__(self):
        self.requests = 0
        self.cancelled = asyncio.Event()

    async def __call__(self, messages, info):
        from pydantic_ai.models.function import DeltaToolCall

        self.requests += 1
        if self.requests == 1:
            yield {0: DeltaToolCall(name="lookup", json_args="{}")}
            return
        yield "first"
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        yield "never sent"


async def _stream_then_disconnect(ai, params):
    """Serve the stream as the router does over an ASGI 2.3 scope, as uvicorn gives, and
    disconnect once the first event has gone out. Returns the body chunks sent."""
    response = StreamingResponse(_run_agent_stream(ai, params), media_type="text/event-stream")
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "method": "POST",
             "path": "/ai/agents/test-agent/run", "headers": []}
    first_event = asyncio.Event()
    sent = []
    requested = False

    async def receive():
        nonlocal requested
        if not requested:
            requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await first_event.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            sent.append(message["body"].decode())
            first_event.set()

    await asyncio.wait_for(response(scope, receive, send), STOP_WITHIN_SECONDS)
    return sent


@pytest.fixture
def slow_agent():
    from pydantic_ai.models.function import FunctionModel

    model = SlowModel()
    ai = make_ai_with_agent()
    runs = _recording(ai)
    with ai._kirak_agents["test-agent"]._agent.override(model=FunctionModel(stream_function=model)):
        yield ai, model, runs


async def test_a_disconnect_cancels_the_model_request_in_flight(slow_agent):
    ai, model, _ = slow_agent
    sent = await _stream_then_disconnect(ai, {"agent": "test-agent", "prompt": "hi"})
    assert model.cancelled.is_set()
    assert model.requests == 2  # no request after the disconnect
    assert "first" in "".join(sent)
    assert "never sent" not in "".join(sent) and '"done"' not in "".join(sent)


async def test_a_disconnected_run_is_recorded_with_what_it_spent(slow_agent):
    ai, _, runs = slow_agent
    await _stream_then_disconnect(ai, {"agent": "test-agent", "prompt": "hi"})
    assert len(runs) == 1
    assert runs[0]["status"] == "failed"
    assert runs[0]["error_code"] == "CLIENT_DISCONNECTED"
    # The tool-call request completed before the disconnect; its tokens were spent
    assert runs[0]["input_tokens"] > 0

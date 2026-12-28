# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""An anthropic: request must map and send. With anthropic SDK 2.x, pydantic-ai 2.56's message
mapping called BetaMessageParam, a Union there, and every call failed with TypeError."""
import json

import pytest

pytest.importorskip("pydantic_ai.models.anthropic")

from anthropic import AsyncAnthropic, _base_client  # noqa: E402
from pydantic_ai import Agent  # noqa: E402
from pydantic_ai.models.anthropic import AnthropicModel  # noqa: E402
from pydantic_ai.providers.anthropic import AnthropicProvider  # noqa: E402

# Some anthropic releases send through their own httpx fork and refuse an httpx client
http = getattr(_base_client, "httpx2", None) or _base_client.httpx

ANSWER = {
    "id": "msg_test",
    "type": "message",
    "role": "assistant",
    "model": "claude-haiku-4-5",
    "content": [{"type": "text", "text": "pong"}],
    "stop_reason": "end_turn",
    "stop_sequence": None,
    "usage": {"input_tokens": 12, "output_tokens": 1},
}


def _events() -> bytes:
    """ANSWER as the Messages API's server-sent events, for a client that asks for a stream."""
    start = {**ANSWER, "content": [], "stop_reason": None, "usage": {"input_tokens": 12, "output_tokens": 0}}
    events = [
        ("message_start", {"type": "message_start", "message": start}),
        ("content_block_start", {"type": "content_block_start", "index": 0,
                                 "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                 "delta": {"type": "text_delta", "text": "pong"}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                           "usage": {"output_tokens": 1}}),
        ("message_stop", {"type": "message_stop"}),
    ]
    return "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events).encode()


def _agent(sent: list) -> Agent:
    def handler(request):
        body = json.loads(request.content)
        sent.append(body)
        if body.get("stream"):
            return http.Response(200, content=_events(), headers={"content-type": "text/event-stream"})
        return http.Response(200, json=ANSWER)

    client = AsyncAnthropic(api_key="test-key", http_client=http.AsyncClient(transport=http.MockTransport(handler)))
    model = AnthropicModel("claude-haiku-4-5", provider=AnthropicProvider(anthropic_client=client))
    return Agent(model, system_prompt="Answer in one word.")


async def test_a_request_with_history_maps_and_returns_the_answer():
    sent = []
    agent = _agent(sent)
    first = await agent.run("ping")
    second = await agent.run("again", message_history=first.all_messages())
    assert (first.output, second.output) == ("pong", "pong")
    # The second request carries the first turn: user, assistant, user
    assert [m["role"] for m in sent[1]["messages"]] == ["user", "assistant", "user"]

"""A run's max_budget_usd can lower the agent's cap, never raise it.

A caller's max_budget_usd replaced the agent file's, so a request could raise an agent's cost
cap as high as it liked, on streamed and non-streamed runs alike.
"""
from decimal import Decimal

import pytest

from kirak.ai.ai import run_budget
from kirak.core.exceptions import KirakException
from tests.test_ai.test_ai import _collect_sse, make_ai_with_agent

USER = {"role": "user", "user_id": 1, "id": 1}


def _defn(cap):
    return make_ai_with_agent(max_budget_usd=cap)._kirak_agents["test-agent"].defn


@pytest.mark.parametrize("cap, asked, expected", [
    (0.50, None, 0.50),    # nothing asked: the agent's cap
    (0.50, 0.10, 0.10),    # lower: allowed
    (0.50, 0.50, 0.50),    # equal: allowed
    (None, 0.10, 0.10),    # no cap in the agent file: the caller may set one
    (None, None, None),
])
def test_budget(cap, asked, expected):
    params = {} if asked is None else {"max_budget_usd": asked}
    assert run_budget(_defn(cap), params) == expected


def test_a_higher_budget_is_refused():
    with pytest.raises(KirakException) as exc:
        run_budget(_defn(0.50), {"max_budget_usd": 5})
    assert exc.value.code == "VALIDATION_ERROR" and exc.value.status_code == 400
    assert "0.5" in exc.value.message


@pytest.mark.parametrize("asked", [0, -1, "1", True, float("nan")])
def test_a_budget_that_is_not_a_positive_number_is_refused(asked):
    with pytest.raises(KirakException) as exc:
        run_budget(_defn(0.50), {"max_budget_usd": asked})
    assert exc.value.code == "VALIDATION_ERROR"


async def test_a_run_cannot_raise_the_cap(monkeypatch):
    from kirak.ai.kirak_agent import KirakAgent
    called = []
    monkeypatch.setattr(KirakAgent, "run", lambda *a, **kw: called.append(kw))
    ai = make_ai_with_agent(max_budget_usd=0.50)
    with pytest.raises(KirakException) as exc:
        await ai.run_agent({"agent": "test-agent", "prompt": "hi", "max_budget_usd": 100})
    assert exc.value.code == "VALIDATION_ERROR"
    assert called == []  # nothing ran


async def test_a_streamed_run_cannot_raise_the_cap(monkeypatch):
    import pydantic_ai
    from kirak.ai.router import _run_agent_stream
    called = []
    monkeypatch.setattr(pydantic_ai.Agent, "run_stream", lambda *a, **kw: called.append(kw))
    ai = make_ai_with_agent(max_budget_usd=0.50)
    events = await _collect_sse(_run_agent_stream(ai, {"agent": "test-agent", "prompt": "hi", "max_budget_usd": 100}, USER))
    assert events == [{"type": "error", "code": "VALIDATION_ERROR", "message": events[0]["message"]}]
    assert called == []


async def test_a_streamed_run_takes_a_lower_budget(monkeypatch):
    import pydantic_ai
    from kirak.ai.router import _run_agent_stream
    seen = {}

    class Stream:
        async def stream_text(self, delta=False):
            yield "ok"

        async def get_output(self):
            return "ok"

        usage = None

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
    ai = make_ai_with_agent(max_budget_usd=0.50)
    await _collect_sse(_run_agent_stream(ai, {"agent": "test-agent", "prompt": "hi", "max_budget_usd": 0.1}, USER))
    assert seen["usage_limits"].cost_limit == Decimal("0.1")


def test_the_run_route_refuses_before_streaming(monkeypatch):
    from fastapi.testclient import TestClient
    from kirak.ai.router import get_router
    from kirak.kirak_instance import create_app
    from tests.test_ai.test_router import _sign_in

    ai = make_ai_with_agent(max_budget_usd=0.50)
    ai.config.agents = []
    app = create_app(title="t")
    app.include_router(get_router(ai), prefix="/ai")
    _sign_in(monkeypatch, USER)
    response = TestClient(app, raise_server_exceptions=False).post(
        "/ai/agents/test-agent/run", json={"prompt": "hi", "stream": True, "max_budget_usd": 100})
    assert response.status_code == 400
    assert response.json()["error"] == "VALIDATION_ERROR"

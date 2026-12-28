# SPDX-License-Identifier: Apache-2.0
"""kirak.agent(name).tool(fn) at startup keeps the agent unbuilt until its first use.

Registering a Python tool built the agent at once, so an app with one paid the pydantic-ai
import (about 1.9s) at startup. Startup is kept fast; the first run of the agent builds it.
"""
from types import SimpleNamespace

import pytest

from kirak.ai.agent_definition import AgentDefinition
from kirak.ai.agent_scope import AgentScope
from kirak.ai.ai import AI
from kirak.ai.exceptions import AIConfigurationError
from kirak.kirak_instance import Kirak


def _ai(access="User"):
    ai = AI()
    defn = AgentDefinition(name="support", description="", model="test", instructions="", tools=[],
                           input_schema={}, output_schema=None, access=access)
    ai._agent_definitions = {"support": defn}
    return ai


def lookup(record_id: int) -> dict:
    """Look a record up."""
    return {"id": record_id}


def ask_user(question: str) -> str:
    """Ask the user."""
    return question


def test_kirak_agent_returns_a_scope_that_builds_nothing():
    ai = _ai()
    scope = Kirak.agent(SimpleNamespace(ai=ai), "support")
    assert isinstance(scope, AgentScope)
    scope.tool(lookup)
    assert ai._kirak_agents == {}


def test_the_tool_is_on_the_agent_once_it_is_built():
    ai = _ai()
    scope = AgentScope("support", ai)
    scope.tool(lookup)
    scope.tool(ask_user, ends_run=True)
    agent = ai.ensure_agent("support")
    assert {"lookup", "ask_user"} <= agent._registered_tools
    assert [fn for fn, _ in agent._run_ending_tools] == [ask_user]


def test_tool_works_as_a_decorator_with_and_without_options():
    ai = _ai()
    scope = AgentScope("support", ai)

    @scope.tool
    def plain(x: str) -> str:
        """Plain."""
        return x

    @scope.tool(requires_confirmation=True, timeout=5)
    def guarded(x: str) -> str:
        """Guarded."""
        return x

    assert plain("a") == "a" and guarded("b") == "b"
    assert [(fn.__name__, kw) for fn, kw in ai._pending_tools["support"]] == [
        ("plain", {}), ("guarded", {"requires_confirmation": True, "timeout": 5})]


def test_an_unknown_agent_is_refused_at_registration():
    with pytest.raises(ValueError, match="No agent 'nope'"):
        AgentScope("nope", _ai()).tool(lookup)


@pytest.mark.parametrize("access, kwargs", [
    ("Guest", {"requires_confirmation": True}),      # approvals need a signed-in caller
    ("User", {"requires_confirmation": True, "ends_run": True}),
])
def test_bad_tool_options_are_refused_at_registration_not_first_use(access, kwargs):
    ai = _ai(access)
    with pytest.raises(AIConfigurationError):
        AgentScope("support", ai).tool(lookup, **kwargs)
    assert ai._kirak_agents == {} and not ai._pending_tools

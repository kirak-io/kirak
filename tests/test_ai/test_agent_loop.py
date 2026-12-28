# SPDX-License-Identifier: Apache-2.0
"""The agent loop: definitions, loader, hooks, budgets, trace, approvals and run_agent."""

import json
import os
import pytest
import tempfile
from pathlib import Path

from kirak.core.exceptions import KirakException


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_ai():
    from kirak.ai.ai import AI
    return AI()


def make_ai_with_agent(name="test-agent", kirak_instance=None, **defn_kwargs):
    """Return AI with a pre-loaded named KirakAgent using pydantic-ai's test model."""
    from kirak.ai.ai import AI
    from kirak.ai.agent_definition import AgentDefinition
    from kirak.ai.kirak_agent import KirakAgent
    ai = AI(kirak_instance=kirak_instance)
    defn_fields = dict(
        name=name, description="", model="test", instructions="",
        tools=[], input_schema={}, output_schema=None,
    )
    defn_fields.update(defn_kwargs)
    defn = AgentDefinition(**defn_fields)
    ai._kirak_agents[name] = KirakAgent(defn, kirak_instance)
    return ai


class _FakeMonitoring:
    """Records enqueue_ai_run/enqueue_ai_tool_call calls."""

    def __init__(self):
        self.runs = []
        self.tool_calls = []

    def enqueue_ai_run(self, record):
        self.runs.append(record)

    def enqueue_ai_tool_call(self, record):
        self.tool_calls.append(record)


def make_ai_with_monitoring(**defn_kwargs):
    from types import SimpleNamespace
    monitoring = _FakeMonitoring()
    ai = make_ai_with_agent(kirak_instance=SimpleNamespace(monitoring=monitoring), **defn_kwargs)
    return ai, monitoring


# ---------------------------------------------------------------------------
# AgentDefinition and ToolDeclaration
# ---------------------------------------------------------------------------

class TestAgentDefinition:
    def test_tool_declaration_defaults(self):
        from kirak.core.tool_declarations import ToolDeclaration
        t = ToolDeclaration(name="customer_get", operation="customer.get")
        assert t.requires_confirmation is None
        assert t.timeout is None
        assert t.params is None

    def test_agent_definition_fields(self):
        from kirak.ai.agent_definition import AgentDefinition
        defn = AgentDefinition(
            name="test-agent",
            description="A test agent",
            model="openai:gpt-4o",
            instructions="Be helpful.",
            tools=[],
            input_schema={},
            output_schema=None,
        )
        assert defn.name == "test-agent"
        assert defn.conversation is True
        assert defn.max_turns == 10
        assert defn.access == "User"
        assert defn.rate_limit_per_minute == 60

    def test_agent_definition_new_fields(self):
        from kirak.ai.agent_definition import AgentDefinition
        defn = AgentDefinition(
            name="quality-agent",
            description="",
            model="openai:gpt-4o",
            instructions="Help.",
            tools=[],
            input_schema={},
            output_schema=None,
            goal_condition="len(result) > 10",
            max_iterations=3,
            reviewer_model="openai:gpt-4o-mini",
            quality_rubric="Rate clarity 1-5",
            quality_threshold=3,
        )
        assert defn.goal_condition == "len(result) > 10"
        assert defn.max_iterations == 3
        assert defn.reviewer_model == "openai:gpt-4o-mini"
        assert defn.quality_rubric == "Rate clarity 1-5"
        assert defn.quality_threshold == 3


# ---------------------------------------------------------------------------
# AgentLoader
# ---------------------------------------------------------------------------

class TestAgentLoader:
    def _write_agent(self, tmp: Path, filename: str, data: dict) -> Path:
        p = tmp / filename
        p.write_text(json.dumps(data), encoding="utf-8")
        return p

    def test_missing_dir_returns_empty(self):
        from kirak.ai.agent_loader import load_agents
        assert load_agents("/no/such/dir") == []

    def test_empty_dir_returns_empty(self, tmp_path):
        from kirak.ai.agent_loader import load_agents
        assert load_agents(str(tmp_path)) == []

    def test_loads_valid_agent(self, tmp_path):
        from kirak.ai.agent_loader import load_agents
        self._write_agent(tmp_path, "cs.json", {
            "name": "cs",
            "model": "openai:gpt-4o",
            "instructions": "Help customers.",
            "tools": {},
        })
        agents = load_agents(str(tmp_path))
        assert len(agents) == 1
        assert agents[0].name == "cs"
        assert agents[0].model == "openai:gpt-4o"

    def test_missing_name_raises(self, tmp_path):
        from kirak.ai.agent_loader import load_agents
        from kirak.ai.exceptions import AIConfigurationError
        self._write_agent(tmp_path, "bad.json", {
            "model": "openai:gpt-4o",
            "instructions": "x",
        })
        with pytest.raises(AIConfigurationError, match="missing required"):
            load_agents(str(tmp_path))

    def test_invalid_name_format_raises(self, tmp_path):
        from kirak.ai.agent_loader import load_agents
        from kirak.ai.exceptions import AIConfigurationError
        self._write_agent(tmp_path, "bad.json", {
            "name": "My Agent",
            "model": "openai:gpt-4o",
            "instructions": "x",
        })
        with pytest.raises(AIConfigurationError, match="lowercase"):
            load_agents(str(tmp_path))

    def test_model_without_prefix_raises(self, tmp_path):
        from kirak.ai.agent_loader import load_agents
        from kirak.ai.exceptions import AIConfigurationError
        self._write_agent(tmp_path, "bad.json", {
            "name": "test",
            "model": "gpt-4o",
            "instructions": "x",
        })
        with pytest.raises(AIConfigurationError, match="provider:name"):
            load_agents(str(tmp_path))

    def test_missing_instructions_raises(self, tmp_path):
        from kirak.ai.agent_loader import load_agents
        from kirak.ai.exceptions import AIConfigurationError
        self._write_agent(tmp_path, "bad.json", {
            "name": "test",
            "model": "openai:gpt-4o",
        })
        with pytest.raises(AIConfigurationError, match="instructions"):
            load_agents(str(tmp_path))

    def test_instructions_file_resolved(self, tmp_path):
        from kirak.ai.agent_loader import load_agents
        (tmp_path / "system.md").write_text("Be helpful.", encoding="utf-8")
        self._write_agent(tmp_path, "a.json", {
            "name": "a",
            "model": "openai:gpt-4o",
            "instructions_file": "system.md",
        })
        agents = load_agents(str(tmp_path))
        assert agents[0].instructions == "Be helpful."

    def test_instructions_file_strips_frontmatter(self, tmp_path):
        from kirak.ai.agent_loader import load_agents
        (tmp_path / "sys.md").write_text("---\ntitle: test\n---\nActual instructions.", encoding="utf-8")
        self._write_agent(tmp_path, "a.json", {
            "name": "a",
            "model": "openai:gpt-4o",
            "instructions_file": "sys.md",
        })
        agents = load_agents(str(tmp_path))
        assert agents[0].instructions == "Actual instructions."

    def test_native_tool_map_form(self, tmp_path):
        from kirak.ai.agent_loader import load_agents
        self._write_agent(tmp_path, "a.json", {
            "name": "a",
            "model": "openai:gpt-4o",
            "instructions": "x",
            "tools": {"customer_get": {"operation": "customer.get"}},
        })
        agents = load_agents(str(tmp_path))
        assert agents[0].tools[0].operation == "customer.get"
        assert agents[0].tools[0].name == "customer_get"

    def test_native_tool_with_options(self, tmp_path):
        from kirak.ai.agent_loader import load_agents
        self._write_agent(tmp_path, "a.json", {
            "name": "a",
            "model": "openai:gpt-4o",
            "instructions": "x",
            "tools": {"order_list": {"operation": "order.list", "requires_confirmation": True}},
        })
        agents = load_agents(str(tmp_path))
        tool = agents[0].tools[0]
        assert tool.operation == "order.list"
        assert tool.requires_confirmation is True

    def test_old_array_format_rejected(self, tmp_path):
        """Old array format is rejected cleanly with a schema error."""
        from kirak.ai.agent_loader import load_agents
        from kirak.ai.exceptions import AIConfigurationError
        self._write_agent(tmp_path, "a.json", {
            "name": "a",
            "model": "openai:gpt-4o",
            "instructions": "x",
            "tools": [{"ref": "order.delete"}],
        })
        with pytest.raises(AIConfigurationError, match="is not of type 'object'"):
            load_agents(str(tmp_path))

    def test_unknown_tool_property_rejected(self, tmp_path):
        from kirak.ai.agent_loader import load_agents
        from kirak.ai.exceptions import AIConfigurationError
        self._write_agent(tmp_path, "a.json", {
            "name": "a",
            "model": "openai:gpt-4o",
            "instructions": "x",
            "tools": {"order_delete": {"operation": "order.delete", "ai_restricted": True}},
        })
        with pytest.raises(AIConfigurationError, match="'ai_restricted' was unexpected"):
            load_agents(str(tmp_path))

    def test_invalid_json_raises(self, tmp_path):
        from kirak.ai.agent_loader import load_agents
        from kirak.ai.exceptions import AIConfigurationError
        (tmp_path / "bad.json").write_text("not json", encoding="utf-8")
        with pytest.raises(AIConfigurationError, match="Invalid JSON"):
            load_agents(str(tmp_path))

    def test_invalid_access_raises(self, tmp_path):
        from kirak.ai.agent_loader import load_agents
        from kirak.ai.exceptions import AIConfigurationError
        self._write_agent(tmp_path, "a.json", {
            "name": "a",
            "model": "openai:gpt-4o",
            "instructions": "x",
            "access": "SuperAdmin",
        })
        with pytest.raises(AIConfigurationError, match="access"):
            load_agents(str(tmp_path))

    def test_guest_agent_with_confirmation_tool_raises(self, tmp_path):
        from kirak.ai.agent_loader import load_agents
        from kirak.ai.exceptions import AIConfigurationError
        self._write_agent(tmp_path, "a.json", {
            "name": "a",
            "model": "openai:gpt-4o",
            "instructions": "x",
            "access": "Guest",
            "tools": {"orders_fetch": {"operation": "orders.fetch", "requires_confirmation": True}},
        })
        with pytest.raises(AIConfigurationError, match="requires_confirmation"):
            load_agents(str(tmp_path))

    def test_guest_agent_without_confirmation_tools_is_valid(self, tmp_path):
        from kirak.ai.agent_loader import load_agents
        self._write_agent(tmp_path, "a.json", {
            "name": "a",
            "model": "openai:gpt-4o",
            "instructions": "x",
            "access": "Guest",
            "tools": {"orders_fetch": {"operation": "orders.fetch"}},
        })
        agents = load_agents(str(tmp_path))
        assert agents[0].access == "Guest"

    def test_valid_access_values_accepted(self, tmp_path):
        from kirak.ai.agent_loader import load_agents
        for level in ("Guest", "User", "Admin", "System"):
            fname = f"agent-{level.lower()}.json"
            self._write_agent(tmp_path, fname, {
                "name": f"agent-{level.lower()}",
                "model": "openai:gpt-4o",
                "instructions": "x",
                "access": level,
            })
        agents = load_agents(str(tmp_path))
        access_values = {a.access for a in agents}
        assert access_values == {"Guest", "User", "Admin", "System"}

    def test_native_tool_params_loaded(self, tmp_path):
        from kirak.ai.agent_loader import load_agents
        self._write_agent(tmp_path, "a.json", {
            "name": "a",
            "model": "openai:gpt-4o",
            "instructions": "x",
            "tools": {"vector_search": {
                "operation": "vector.search",
                "params": {"top_k": {"maximum": 50}},
            }},
        })
        agents = load_agents(str(tmp_path))
        assert agents[0].tools[0].params == {"top_k": {"maximum": 50}}

    def test_native_tool_params_default_none(self, tmp_path):
        from kirak.ai.agent_loader import load_agents
        self._write_agent(tmp_path, "a.json", {
            "name": "a",
            "model": "openai:gpt-4o",
            "instructions": "x",
            "tools": {"customer_get": {"operation": "customer.get"}},
        })
        agents = load_agents(str(tmp_path))
        assert agents[0].tools[0].params is None


# ---------------------------------------------------------------------------
# Native tool open-kwargs schema (KirakTool and _make_typed_tool_fn removed)
# ---------------------------------------------------------------------------

class TestToolParametersResidual:
    def test_no_schema_gives_open_kwargs(self):
        from pydantic_ai.tools import Tool
        async def native(**kwargs): pass
        native.__name__ = "native"
        native.__doc__ = "test"
        t = Tool(native, name="native", description="test")
        schema = t.function_schema.json_schema
        assert schema.get("additionalProperties") is True
        assert schema.get("properties") == {}


# ---------------------------------------------------------------------------
# Kirak Hooks: security gates via pydantic-ai Hooks
# ---------------------------------------------------------------------------

class TestKirakHooks:
    def test_build_kirak_hooks_returns_hooks_and_list(self):
        from pydantic_ai.capabilities.hooks import Hooks
        from kirak.ai.agent_loop import _build_kirak_hooks
        hooks, trace_events = _build_kirak_hooks("test")
        assert isinstance(hooks, Hooks)
        assert isinstance(trace_events, list)
        assert trace_events == []

    def test_hooks_trace_events_list_shared(self):
        from kirak.ai.agent_loop import _build_kirak_hooks
        _, trace_events = _build_kirak_hooks("test")
        assert len(trace_events) == 0

    async def test_run_agent_trace_includes_text_for_test_model(self):
        """Smoke test: run_agent with test model produces a valid trace list."""
        ai = make_ai_with_agent()
        result = await ai.run_agent({"agent": "test-agent", "prompt": "hi"})
        assert result["status"] == "success"
        assert isinstance(result["data"]["trace"], list)

    # -- Tool-call trace: duration_ms and status coverage across all three
    # outcomes (completed / failed). Regression tests for the tool_execute_error
    # bug (see agent_loop.py). Hook funcs are pulled out of the Hooks registry
    # directly (no public accessor) since driving them through a real
    # pydantic-ai run for every outcome would need a fake model per case.

    @staticmethod
    def _get_hook(hooks, key):
        return hooks._registry[key][0].func

    @staticmethod
    def _fake_call(call_id="call-1"):
        from types import SimpleNamespace
        return SimpleNamespace(tool_call_id=call_id)

    @staticmethod
    def _fake_tool_def(name="my_tool"):
        from types import SimpleNamespace
        return SimpleNamespace(name=name)

    async def test_before_tool_execute_appends_tool_call_with_call_id(self):
        from kirak.ai.agent_loop import _build_kirak_hooks
        hooks, trace_events = _build_kirak_hooks("test")
        before = self._get_hook(hooks, "before_tool_execute")
        call = self._fake_call("call-1")

        await before(None, call=call, tool_def=self._fake_tool_def(), args={"x": 1})

        assert len(trace_events) == 1
        assert trace_events[0]["type"] == "tool_call"
        assert trace_events[0]["call_id"] == "call-1"

    async def test_after_tool_execute_appends_completed_result_with_duration(self):
        from kirak.ai.agent_loop import _build_kirak_hooks
        hooks, trace_events = _build_kirak_hooks("test")
        before = self._get_hook(hooks, "before_tool_execute")
        after = self._get_hook(hooks, "after_tool_execute")
        call = self._fake_call("call-1")
        tool_def = self._fake_tool_def()

        await before(None, call=call, tool_def=tool_def, args={})
        await after(None, call=call, tool_def=tool_def, args={}, result="ok")

        assert len(trace_events) == 2
        outcome = trace_events[1]
        assert outcome["type"] == "tool_result"
        assert outcome["status"] == "completed"
        assert outcome["call_id"] == "call-1"
        assert isinstance(outcome["duration_ms"], int)
        assert outcome["duration_ms"] >= 0

    async def test_on_tool_execute_error_appends_failed_result_and_reraises(self):
        """Regression test: a genuinely-failing tool must produce exactly one
        tool_result trace entry with status="failed", and the original error
        must still propagate (this hook only adds telemetry)."""
        from kirak.ai.agent_loop import _build_kirak_hooks
        hooks, trace_events = _build_kirak_hooks("test")
        before = self._get_hook(hooks, "before_tool_execute")
        on_error = self._get_hook(hooks, "on_tool_execute_error")
        call = self._fake_call("call-1")
        tool_def = self._fake_tool_def()
        original_error = ValueError("boom")

        await before(None, call=call, tool_def=tool_def, args={})
        with pytest.raises(ValueError, match="boom"):
            await on_error(None, call=call, tool_def=tool_def, args={}, error=original_error)

        assert len(trace_events) == 2
        outcome = trace_events[1]
        assert outcome["type"] == "tool_result"
        assert outcome["status"] == "failed"
        assert outcome["call_id"] == "call-1"
        assert outcome["result"] is None

    async def test_failed_tool_error_is_redacted_and_capped(self):
        from kirak.ai.agent_loop import _TOOL_ERROR_MAX_CHARS, _build_kirak_hooks
        hooks, trace_events = _build_kirak_hooks("test")
        before = self._get_hook(hooks, "before_tool_execute")
        on_error = self._get_hook(hooks, "on_tool_execute_error")
        call, tool_def = self._fake_call("call-1"), self._fake_tool_def()
        error = ValueError("no customer jane.doe@example.com, password=hunter2 " + "x" * 1000)

        await before(None, call=call, tool_def=tool_def, args={})
        with pytest.raises(ValueError):
            await on_error(None, call=call, tool_def=tool_def, args={}, error=error)

        message = trace_events[1]["error"]
        assert message.startswith("ValueError: no customer ")
        assert "jane.doe@example.com" not in message
        assert "hunter2" not in message
        assert len(message) <= _TOOL_ERROR_MAX_CHARS

    async def test_completed_tool_has_no_error(self):
        from kirak.ai.agent_loop import _build_kirak_hooks
        hooks, trace_events = _build_kirak_hooks("test")
        call, tool_def = self._fake_call("call-1"), self._fake_tool_def()
        await self._get_hook(hooks, "before_tool_execute")(None, call=call, tool_def=tool_def, args={})
        await self._get_hook(hooks, "after_tool_execute")(None, call=call, tool_def=tool_def, args={}, result="ok")
        assert trace_events[1].get("error") is None

    async def test_after_tool_execute_marks_error_envelope_failed(self):
        """A native tool returns a Kirak error envelope instead of raising,
        so after_tool_execute must still record the call as failed with its message."""
        from kirak.ai.agent_loop import _build_kirak_hooks
        hooks, trace_events = _build_kirak_hooks("test")
        before = self._get_hook(hooks, "before_tool_execute")
        after = self._get_hook(hooks, "after_tool_execute")
        call, tool_def = self._fake_call("call-1"), self._fake_tool_def()
        envelope = {"status": "error", "error": "PERMISSION_DENIED",
                    "message": "Role user not authorized", "statusCode": 403}

        await before(None, call=call, tool_def=tool_def, args={})
        await after(None, call=call, tool_def=tool_def, args={}, result=envelope)

        outcome = trace_events[1]
        assert outcome["status"] == "failed"
        assert "not authorized" in outcome["error"]

    async def test_after_tool_execute_error_envelope_message_redacted_and_capped(self):
        from kirak.ai.agent_loop import _TOOL_ERROR_MAX_CHARS, _build_kirak_hooks
        hooks, trace_events = _build_kirak_hooks("test")
        before = self._get_hook(hooks, "before_tool_execute")
        after = self._get_hook(hooks, "after_tool_execute")
        call, tool_def = self._fake_call("call-1"), self._fake_tool_def()
        envelope = {"status": "error", "error": "VALIDATION_ERROR",
                    "message": "bad jane.doe@example.com password=hunter2 " + "x" * 1000,
                    "statusCode": 400}

        await before(None, call=call, tool_def=tool_def, args={})
        await after(None, call=call, tool_def=tool_def, args={}, result=envelope)

        message = trace_events[1]["error"]
        assert "jane.doe@example.com" not in message
        assert "hunter2" not in message
        assert len(message) <= _TOOL_ERROR_MAX_CHARS

    async def test_call_ids_pair_correctly_across_two_concurrent_tool_starts(self):
        """_tool_starts is keyed by tool_call_id, not a single shared slot --
        two overlapping in-flight calls must not clobber each other's start
        time."""
        from kirak.ai.agent_loop import _build_kirak_hooks
        hooks, trace_events = _build_kirak_hooks("test")
        before = self._get_hook(hooks, "before_tool_execute")
        after = self._get_hook(hooks, "after_tool_execute")
        tool_def = self._fake_tool_def()

        call_a = self._fake_call("call-a")
        call_b = self._fake_call("call-b")
        await before(None, call=call_a, tool_def=tool_def, args={})
        await before(None, call=call_b, tool_def=tool_def, args={})

        await after(None, call=call_b, tool_def=tool_def, args={}, result="b-result")
        await after(None, call=call_a, tool_def=tool_def, args={}, result="a-result")

        results_by_call_id = {e["call_id"]: e for e in trace_events if e["type"] == "tool_result"}
        assert results_by_call_id["call-a"]["result"] == "a-result"
        assert results_by_call_id["call-b"]["result"] == "b-result"


# ---------------------------------------------------------------------------
# Budget enforcement
# ---------------------------------------------------------------------------

class TestBudgetEnforcement:
    def test_build_usage_limits_none_when_no_args(self):
        from kirak.ai.agent_loop import _build_usage_limits
        assert _build_usage_limits() is None

    def test_build_usage_limits_with_max_turns(self):
        from kirak.ai.agent_loop import _build_usage_limits
        limits = _build_usage_limits(max_turns=5)
        assert limits is not None
        assert limits.request_limit == 5

    def test_build_usage_limits_with_budget_sets_cost_limit(self):
        from decimal import Decimal
        from kirak.ai.agent_loop import _build_usage_limits
        limits = _build_usage_limits(max_budget_usd=0.10)
        assert limits is not None
        assert limits.cost_limit == Decimal("0.10")
        assert limits.request_limit is None  # no turn cap

    def test_build_usage_limits_with_turns_and_budget(self):
        from decimal import Decimal
        from kirak.ai.agent_loop import _build_usage_limits
        limits = _build_usage_limits(max_turns=5, max_budget_usd=0.05)
        assert limits.request_limit == 5
        assert limits.cost_limit == Decimal("0.05")

    def test_build_usage_limits_budget_only_no_default_turn_cap(self):
        # request_limit must be None (not pydantic-ai's default of 50) when only budget is set.
        from kirak.ai.agent_loop import _build_usage_limits
        limits = _build_usage_limits(max_budget_usd=0.20)
        assert limits.request_limit is None

    def test_build_usage_limits_none_when_no_budget_no_turns(self):
        from kirak.ai.agent_loop import _build_usage_limits
        assert _build_usage_limits(max_budget_usd=None) is None


# ---------------------------------------------------------------------------
# Trace and usage builders
# ---------------------------------------------------------------------------

class TestTraceAndUsage:
    def test_build_usage_dict_structure(self):
        from kirak.ai.agent_loop import build_usage_dict

        class FakeUsage:
            input_tokens = 10
            output_tokens = 20
            requests = 2
            cost = 0.001

        d = build_usage_dict(FakeUsage())
        assert d["input_tokens"] == 10
        assert d["output_tokens"] == 20
        assert d["total_tokens"] == 30
        assert d["requests"] == 2
        assert abs(d["cost_usd"] - 0.001) < 1e-9

    def test_build_usage_dict_null_cost(self):
        from kirak.ai.agent_loop import build_usage_dict

        class FakeUsage:
            input_tokens = 5
            output_tokens = 5
            requests = 1
            cost = None

        d = build_usage_dict(FakeUsage())
        assert d["cost_usd"] is None

    def test_build_usage_dict_no_cost_attribute_at_all(self):
        """Regression test: newer pydantic-ai RunUsage objects have no
        `cost` attribute at all (not even None) -- build_usage_dict must
        not crash, and report cost_usd: None the same as the null-cost
        case above."""
        from kirak.ai.agent_loop import build_usage_dict

        class FakeUsage:
            input_tokens = 5
            output_tokens = 5
            requests = 1

        d = build_usage_dict(FakeUsage())
        assert d["cost_usd"] is None
        assert d["total_tokens"] == 10

    @pytest.mark.parametrize("detail_key", ["thoughts_tokens", "reasoning_tokens", "thinking_tokens"])
    def test_build_usage_dict_reads_each_providers_thinking_tokens(self, detail_key):
        """Gemini, OpenAI and Anthropic report thinking under their own details key,
        as part of output_tokens; cached input is pydantic-ai's cache_read_tokens."""
        from pydantic_ai.usage import RunUsage
        from kirak.ai.agent_loop import build_usage_dict

        usage = RunUsage(input_tokens=100, output_tokens=50, cache_read_tokens=60, details={detail_key: 30})
        d = build_usage_dict(usage)
        assert (d["thinking_tokens"], d["cached_input_tokens"]) == (30, 60)
        assert d["output_tokens"] == 50 and d["total_tokens"] == 150

    def test_build_usage_dict_no_token_details(self):
        from kirak.ai.agent_loop import build_usage_dict

        class FakeUsage:
            input_tokens = 5
            output_tokens = 5
            requests = 1

        d = build_usage_dict(FakeUsage())
        assert (d["thinking_tokens"], d["cached_input_tokens"]) == (0, 0)

    def test_build_trace_empty_messages(self):
        from kirak.ai.agent_loop import build_trace

        class FakeResult:
            def all_messages(self):
                return []
            def new_messages(self):
                return []

        assert build_trace(FakeResult()) == []

    def test_build_trace_extra_events_prepended(self):
        from kirak.ai.agent_loop import build_trace

        class FakeResult:
            def all_messages(self):
                return []
            def new_messages(self):
                return []

        extra = [
            {"type": "llm_call", "model": "test", "duration_ms": 100},
            {"type": "tool_call", "name": "my_tool", "args": {"x": 1}},
        ]
        trace = build_trace(FakeResult(), extra_events=extra)
        assert trace[0]["type"] == "llm_call"
        assert trace[1]["type"] == "tool_call"
        assert trace[1]["name"] == "my_tool"

    def test_build_trace_extracts_text_from_messages(self):
        from kirak.ai.agent_loop import build_trace

        class TextPart:
            content = "hello world"

        class FakeMsg:
            parts = [TextPart()]

        class FakeResult:
            def all_messages(self):
                return [FakeMsg()]
            def new_messages(self):
                return [FakeMsg()]

        trace = build_trace(FakeResult())
        assert trace[0] == {"type": "text", "content": "hello world"}

    def test_build_trace_excludes_conversation_history(self):
        from kirak.ai.agent_loop import build_trace

        class TextPart:
            def __init__(self, content):
                self.content = content

        class FakeMsg:
            def __init__(self, content):
                self.parts = [TextPart(content)]

        class FakeResult:
            def all_messages(self):
                return [FakeMsg("earlier turn"), FakeMsg("this turn")]

            def new_messages(self):
                return [FakeMsg("this turn")]

        assert build_trace(FakeResult()) == [{"type": "text", "content": "this turn"}]

    def test_build_trace_skips_empty_text(self):
        from kirak.ai.agent_loop import build_trace

        class TextPart:
            content = ""

        class FakeMsg:
            parts = [TextPart()]

        class FakeResult:
            def all_messages(self):
                return [FakeMsg()]
            def new_messages(self):
                return [FakeMsg()]

        assert build_trace(FakeResult()) == []


# ---------------------------------------------------------------------------
# Approval store (async, Redis-backed with in-memory fallback)
# ---------------------------------------------------------------------------

class TestApprovalStore:
    async def test_store_and_retrieve(self):
        from kirak.ai.agent_loop import _store_approval, _get_approval
        await _store_approval(None, "ap-1", {"tool": "refund", "args": {}})
        data = await _get_approval(None, "ap-1")
        assert data is not None
        assert data["tool"] == "refund"

    async def test_delete_removes_entry(self):
        from kirak.ai.agent_loop import _store_approval, _get_approval, _delete_approval
        await _store_approval(None, "ap-2", {"tool": "x"})
        await _delete_approval(None, "ap-2")
        assert await _get_approval(None, "ap-2") is None

    async def test_unknown_id_returns_none(self):
        from kirak.ai.agent_loop import _get_approval
        assert await _get_approval(None, "no-such-id-xyz") is None

    async def test_expired_entry_returns_none(self, monkeypatch):
        import kirak.ai.agent_loop as loop_mod
        from kirak.ai.agent_loop import _store_approval, _get_approval
        await _store_approval(None, "ap-3", {"tool": "x"})
        original_time = loop_mod.time.time
        monkeypatch.setattr(loop_mod.time, "time", lambda: original_time() + 7200)
        assert await _get_approval(None, "ap-3") is None

    async def test_delete_reports_whether_it_removed(self):
        from kirak.ai.agent_loop import _store_approval, _delete_approval
        await _store_approval(None, "ap-del", {"tool": "x"})
        assert await _delete_approval(None, "ap-del") is True   # claimed
        assert await _delete_approval(None, "ap-del") is False  # already gone


def _approval_state(user_id=1, agent_name="a"):
    return {"user_id": user_id, "agent_name": agent_name, "prompt": "hi",
            "original_params": {"agent": agent_name}, "message_history": "[]",
            "pending_approvals": []}


class TestConsumeApproval:
    """Authorization and atomic-claim behaviour shared by both resume paths."""

    async def test_owner_claims_and_state_returned(self):
        from kirak.ai.agent_loop import _store_approval, consume_approval, _get_approval
        await _store_approval(None, "c-1", _approval_state(user_id=7))
        state = await consume_approval(None, "c-1", caller={"user_id": 7}, agent_name="a")
        assert state["user_id"] == 7
        assert await _get_approval(None, "c-1") is None  # consumed

    async def test_missing_raises_not_found(self):
        from kirak.ai.agent_loop import consume_approval
        with pytest.raises(KirakException) as exc:
            await consume_approval(None, "nope", caller={"user_id": 1})
        assert exc.value.code == "APPROVAL_NOT_FOUND"

    async def test_wrong_owner_forbidden_and_not_consumed(self):
        from kirak.ai.agent_loop import _store_approval, consume_approval, _get_approval
        await _store_approval(None, "c-2", _approval_state(user_id=7))
        with pytest.raises(KirakException) as exc:
            await consume_approval(None, "c-2", caller={"user_id": 8}, agent_name="a")
        assert exc.value.code == "FORBIDDEN"
        assert await _get_approval(None, "c-2") is not None  # Still there

    async def test_guest_caller_forbidden(self):
        from kirak.ai.agent_loop import _store_approval, consume_approval
        await _store_approval(None, "c-3", _approval_state(user_id=7))
        with pytest.raises(KirakException) as exc:
            await consume_approval(None, "c-3", caller=None, agent_name="a")
        assert exc.value.code == "FORBIDDEN"

    async def test_system_caller_bypasses_owner_check(self):
        from kirak.ai.agent_loop import _store_approval, consume_approval
        await _store_approval(None, "c-4", _approval_state(user_id=7))
        state = await consume_approval(None, "c-4", caller={"role": "system"}, agent_name="a")
        assert state["user_id"] == 7

    async def test_agent_mismatch_forbidden_and_not_consumed(self):
        from kirak.ai.agent_loop import _store_approval, consume_approval, _get_approval
        await _store_approval(None, "c-5", _approval_state(user_id=7, agent_name="other"))
        with pytest.raises(KirakException) as exc:
            await consume_approval(None, "c-5", caller={"user_id": 7}, agent_name="a")
        assert exc.value.code == "FORBIDDEN"
        assert await _get_approval(None, "c-5") is not None

    async def test_concurrent_resumes_only_one_wins(self):
        import asyncio
        from kirak.ai.agent_loop import _store_approval, consume_approval
        await _store_approval(None, "c-6", _approval_state(user_id=7))

        async def claim():
            try:
                await consume_approval(None, "c-6", caller={"user_id": 7}, agent_name="a")
                return True
            except KirakException as e:
                assert e.code == "APPROVAL_NOT_FOUND"
                return False

        results = await asyncio.gather(claim(), claim(), claim())
        assert sum(results) == 1  # exactly one caller consumes the approval


# ---------------------------------------------------------------------------
# run_agent() validation (no API needed)
# ---------------------------------------------------------------------------

class TestRunAgentValidation:
    async def test_none_params(self):
        with pytest.raises(KirakException) as ei:
            await make_ai().run_agent(None)
        assert ei.value.code == "MISSING_PARAMS"

    async def test_empty_dict(self):
        with pytest.raises(KirakException) as ei:
            await make_ai().run_agent({})
        assert ei.value.code == "MISSING_PARAMS"

    async def test_message_accepted_as_prompt(self):
        result = await make_ai_with_agent().run_agent({"agent": "test-agent", "message": "hello"})
        assert result["status"] == "success"

    async def test_prompt_required_without_agent_or_message(self):
        with pytest.raises(KirakException) as ei:
            await make_ai().run_agent({"model": "test"})
        assert ei.value.code == "MISSING_PROMPT"


class TestRunAgentTools:
    async def test_unknown_named_agent_returns_404(self):
        with pytest.raises(KirakException) as ei:
            await make_ai().run_agent({"agent": "no-such-agent", "prompt": "hi"})
        assert ei.value.status_code == 404
        assert ei.value.code == "AGENT_NOT_FOUND"

    async def test_enqueues_ai_run_with_tool_not_used_error_code(self, monkeypatch):
        import pydantic_ai

        async def fake_run(self, *a, **kw):
            class FakeUsage:
                input_tokens = 1
                output_tokens = 1
                total_tokens = 2
                requests = 1
                cost = None
            class FakeResult:
                output = "done, no tool used"
                usage = FakeUsage()
                def all_messages(self_):
                    return []
                def new_messages(self_):
                    return []
            return FakeResult()

        monkeypatch.setattr(pydantic_ai.Agent, "run", fake_run)
        ai, monitoring = make_ai_with_monitoring(require_tool_use=True)
        with pytest.raises(KirakException) as ei:
            await ai.run_agent({"agent": "test-agent", "prompt": "hi"})
        assert ei.value.code == "TOOL_NOT_USED"

        assert len(monitoring.runs) == 1
        assert monitoring.runs[0]["status"] == "failed"
        assert monitoring.runs[0]["error_code"] == "TOOL_NOT_USED"


class TestEnqueueAIMonitoring:
    """Direct tests of ai.py's _enqueue_ai_monitoring -- the shared function
    every _run_agent call site feeds into."""

    async def test_noop_when_monitoring_not_installed(self):
        import time
        from kirak.ai.ai import _enqueue_ai_monitoring
        ai = make_ai()  # no kirak_instance -- _kirak_instance is None
        _enqueue_ai_monitoring(
            ai, "r1", "test:model", None, None, None, None, [], time.monotonic(), "completed", None,
        )  # must not raise

    async def test_enqueues_run_with_derived_provider_and_tool_call_count(self):
        import time
        from kirak.ai.ai import _enqueue_ai_monitoring
        ai, monitoring = make_ai_with_monitoring()
        trace = [
            {"type": "tool_call", "name": "Customer.list", "call_id": "c1"},
            {"type": "tool_result", "call_id": "c1", "status": "completed", "duration_ms": 5},
        ]
        usage_dict = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15, "requests": 1}

        _enqueue_ai_monitoring(
            ai, "r1", "anthropic:claude-sonnet-5", "billing-agent", "conv-1", {"id": "u1"},
            usage_dict, trace, time.monotonic(), "completed", None,
        )

        assert len(monitoring.runs) == 1
        run = monitoring.runs[0]
        assert run["run_id"] == "r1"
        assert run["provider"] == "anthropic"
        assert run["model"] == "anthropic:claude-sonnet-5"
        assert run["agent_name"] == "billing-agent"
        assert run["tool_call_count"] == 1
        assert run["status"] == "completed"
        assert run["conversation_id"] == "conv-1"
        assert run["user_id"] == "u1"

    async def test_enqueues_thinking_and_cached_input_tokens(self):
        import time
        from kirak.ai.ai import _enqueue_ai_monitoring
        ai, monitoring = make_ai_with_monitoring()
        usage_dict = {"input_tokens": 100, "output_tokens": 50, "total_tokens": 150, "requests": 1,
                      "thinking_tokens": 30, "cached_input_tokens": 60}
        _enqueue_ai_monitoring(
            ai, "r1", "google:gemini-3.5-flash", None, None, None, usage_dict, [], time.monotonic(), "completed", None,
        )
        assert (monitoring.runs[0]["thinking_tokens"], monitoring.runs[0]["cached_input_tokens"]) == (30, 60)

    async def test_model_without_colon_keeps_provider_as_whole_model(self):
        import time
        from kirak.ai.ai import _enqueue_ai_monitoring
        ai, monitoring = make_ai_with_monitoring()
        _enqueue_ai_monitoring(
            ai, "r1", "test", None, None, None, None, [], time.monotonic(), "completed", None,
        )
        assert monitoring.runs[0]["provider"] == "test"

    async def test_none_usage_dict_does_not_raise(self):
        import time
        from kirak.ai.ai import _enqueue_ai_monitoring
        ai, monitoring = make_ai_with_monitoring()
        _enqueue_ai_monitoring(
            ai, "r1", "test:model", None, None, None, None, [], time.monotonic(), "pending_approval", None,
        )
        assert monitoring.runs[0]["input_tokens"] is None
        assert monitoring.runs[0]["status"] == "pending_approval"

    async def test_user_id_extracted_from_object_with_id_attribute(self):
        import time
        from types import SimpleNamespace
        from kirak.ai.ai import _enqueue_ai_monitoring
        ai, monitoring = make_ai_with_monitoring()
        _enqueue_ai_monitoring(
            ai, "r1", "test:model", None, None, SimpleNamespace(id="u2"), None, [],
            time.monotonic(), "completed", None,
        )
        assert monitoring.runs[0]["user_id"] == "u2"

    async def test_tool_call_paired_with_outcome_by_call_id(self):
        import time
        from kirak.ai.ai import _enqueue_ai_monitoring
        ai, monitoring = make_ai_with_monitoring()
        trace = [
            {"type": "tool_call", "name": "A", "call_id": "c1"},
            {"type": "tool_call", "name": "B", "call_id": "c2"},
            {"type": "tool_result", "call_id": "c2", "status": "failed", "duration_ms": 9},
            {"type": "tool_result", "call_id": "c1", "status": "completed", "duration_ms": 3},
        ]
        _enqueue_ai_monitoring(
            ai, "r1", "test:model", None, None, None, None, trace, time.monotonic(), "completed", None,
        )

        by_name = {tc["tool_name"]: tc for tc in monitoring.tool_calls}
        assert by_name["A"]["status"] == "completed"
        assert by_name["A"]["duration_ms"] == 3
        assert by_name["B"]["status"] == "failed"
        assert by_name["B"]["duration_ms"] == 9

    async def test_failed_tool_call_row_carries_error_message(self):
        import time
        from kirak.ai.ai import _enqueue_ai_monitoring
        ai, monitoring = make_ai_with_monitoring()
        trace = [
            {"type": "tool_call", "name": "A", "call_id": "c1"},
            {"type": "tool_call", "name": "B", "call_id": "c2"},
            {"type": "tool_result", "call_id": "c1", "status": "completed", "duration_ms": 3},
            {"type": "tool_result", "call_id": "c2", "status": "failed", "duration_ms": 9,
             "error": "ValueError: no customer 42"},
        ]
        _enqueue_ai_monitoring(
            ai, "r1", "test:model", None, None, None, None, trace, time.monotonic(), "completed", None,
        )

        by_name = {tc["tool_name"]: tc for tc in monitoring.tool_calls}
        assert by_name["A"]["error_message"] is None
        assert by_name["B"]["error_message"] == "ValueError: no customer 42"

    async def test_tool_call_without_matching_outcome_gets_none_fields(self):
        import time
        from kirak.ai.ai import _enqueue_ai_monitoring
        ai, monitoring = make_ai_with_monitoring()
        trace = [{"type": "tool_call", "name": "A", "call_id": "c1"}]

        _enqueue_ai_monitoring(
            ai, "r1", "test:model", None, None, None, None, trace, time.monotonic(), "completed", None,
        )

        assert len(monitoring.tool_calls) == 1
        assert monitoring.tool_calls[0]["duration_ms"] is None
        assert monitoring.tool_calls[0]["status"] is None


class TestRunAgentGenericFailureMonitoring:
    """error_code on the generic-failure enqueue path must be the short,
    stable `code` (e.g. "USER_ERROR"), never the free-text exception
    message."""

    async def test_error_code_is_short_code_not_message(self, monkeypatch):
        import pydantic_ai
        from pydantic_ai import UserError

        async def raise_user_error(self, *a, **kw):
            raise UserError("this is a long free-text explanation of what went wrong")

        monkeypatch.setattr(pydantic_ai.Agent, "run", raise_user_error)
        ai, monitoring = make_ai_with_monitoring()
        with pytest.raises(KirakException):
            await ai.run_agent({"agent": "test-agent", "prompt": "hi"})

        assert len(monitoring.runs) == 1
        assert monitoring.runs[0]["status"] == "failed"
        assert monitoring.runs[0]["error_code"] == "USER_ERROR"


# ---------------------------------------------------------------------------
# _run_agent approval_required success path
# ---------------------------------------------------------------------------

class TestRunAgentApprovalRequired:
    async def test_confirmation_required_returns_approval_success(self, monkeypatch):
        import pydantic_ai
        from kirak.ai.agent_loop import _ApprovalRequested

        async def raise_approval(self, *a, **kw):
            raise _ApprovalRequested("approval-test-123")

        monkeypatch.setattr(pydantic_ai.Agent, "run", raise_approval)
        result = await make_ai_with_agent().run_agent({"agent": "test-agent", "prompt": "please refund"})
        assert result["status"] == "success"
        assert result["data"]["status"] == "approval_required"
        assert result["data"]["approval_id"] == "approval-test-123"

    async def test_enqueues_ai_run_with_pending_approval_status(self, monkeypatch):
        """Regression test: the status literal must be "pending_approval"
        (not "awaiting_approval")."""
        import pydantic_ai
        from kirak.ai.agent_loop import _ApprovalRequested

        async def raise_approval(self, *a, **kw):
            raise _ApprovalRequested("approval-test-123")

        monkeypatch.setattr(pydantic_ai.Agent, "run", raise_approval)
        ai, monitoring = make_ai_with_monitoring()
        await ai.run_agent({"agent": "test-agent", "prompt": "please refund"})

        assert len(monitoring.runs) == 1
        assert monitoring.runs[0]["status"] == "pending_approval"
        assert monitoring.runs[0]["error_code"] is None


# ---------------------------------------------------------------------------
# _run_agent quality review failure
# ---------------------------------------------------------------------------

class TestRunAgentQualityFailed:
    async def test_quality_failed_raises_with_issues_in_details(self, monkeypatch):
        import pydantic_ai
        import kirak.ai.agent_loop as agent_loop_mod

        async def fake_run(self, *a, **kw):
            class FakeUsage:
                input_tokens = 1
                output_tokens = 1
                total_tokens = 2
                requests = 1
                cost = None
            class FakeResult:
                output = "a mediocre answer"
                usage = FakeUsage()
                def all_messages(self_):
                    return []
                def new_messages(self_):
                    return []
            return FakeResult()

        monkeypatch.setattr(pydantic_ai.Agent, "run", fake_run)

        class FakeReview:
            score = 1
            issues = ["too vague", "missing citation"]

        async def fake_review_quality(output, quality_rubric, reviewer_model):
            return FakeReview()

        monkeypatch.setattr(agent_loop_mod, "_review_quality", fake_review_quality)

        ai = make_ai_with_agent(quality_rubric="must be thorough", reviewer_model="test", quality_threshold=2)
        with pytest.raises(KirakException) as ei:
            await ai.run_agent({"agent": "test-agent", "prompt": "hi"})
        assert ei.value.code == "QUALITY_FAILED"
        assert ei.value.status_code == 422
        assert ei.value.details == {
            "issues": ["too vague", "missing citation"],
            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2, "requests": 1, "cost_usd": None,
                      "cached_input_tokens": 0, "thinking_tokens": 0, "thinking_cost_usd": None},
        }
        # The old code smuggled issues into a top-level "data" key alongside
        # "error"/"message"/"status_code"; KirakException has no such key.
        assert not hasattr(ei.value, "data")

    async def test_enqueues_ai_run_with_quality_failed_error_code(self, monkeypatch):
        import pydantic_ai
        import kirak.ai.agent_loop as agent_loop_mod

        async def fake_run(self, *a, **kw):
            class FakeUsage:
                input_tokens = 1
                output_tokens = 1
                total_tokens = 2
                requests = 1
                cost = None
            class FakeResult:
                output = "a mediocre answer"
                usage = FakeUsage()
                def all_messages(self_):
                    return []
                def new_messages(self_):
                    return []
            return FakeResult()

        monkeypatch.setattr(pydantic_ai.Agent, "run", fake_run)

        class FakeReview:
            score = 1
            issues = ["too vague"]

        async def fake_review_quality(output, quality_rubric, reviewer_model):
            return FakeReview()

        monkeypatch.setattr(agent_loop_mod, "_review_quality", fake_review_quality)

        ai, monitoring = make_ai_with_monitoring(quality_rubric="must be thorough", reviewer_model="test", quality_threshold=2)
        with pytest.raises(KirakException):
            await ai.run_agent({"agent": "test-agent", "prompt": "hi"})

        assert len(monitoring.runs) == 1
        assert monitoring.runs[0]["status"] == "failed"
        assert monitoring.runs[0]["error_code"] == "QUALITY_FAILED"

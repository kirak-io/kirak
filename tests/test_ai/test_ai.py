# SPDX-License-Identifier: Apache-2.0
"""Tests for kirak/ai/ -- pydantic-ai based AI module."""

import pytest

from kirak.core.exceptions import KirakException


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_ai():
    from kirak.ai.ai import AI
    return AI()


def make_ai_with_agent(name="test-agent", **defn_kwargs):
    """Return AI with a pre-loaded named KirakAgent using pydantic-ai's test model."""
    from kirak.ai.ai import AI
    from kirak.ai.agent_definition import AgentDefinition
    from kirak.ai.kirak_agent import KirakAgent
    ai = AI()
    defn_fields = dict(
        name=name, description="", model="test", instructions="",
        tools=[], input_schema={}, output_schema=None,
    )
    defn_fields.update(defn_kwargs)
    defn = AgentDefinition(**defn_fields)
    ai._agent_definitions = {name: defn}  # a built agent has its file, as in an app
    ai._kirak_agents[name] = KirakAgent(defn, None)
    return ai


# ---------------------------------------------------------------------------
# AIManifest
# ---------------------------------------------------------------------------

class TestAIManifest:
    def test_aimanifest_has_no_openai_api_key(self):
        """openai_api_key is a secret -- it must not appear on AIManifest."""
        from kirak.core.manifest import AIManifest
        assert not hasattr(AIManifest(), "openai_api_key")

    def test_default_model_is_unset(self):
        from kirak.core.manifest import AIManifest
        m = AIManifest()
        assert m.default_model is None

    def test_custom_default_model(self):
        from kirak.core.manifest import AIManifest
        m = AIManifest(default_model="anthropic:claude-haiku-4-5-20251001")
        assert m.default_model == "anthropic:claude-haiku-4-5-20251001"

    def test_no_per_provider_model_fields(self):
        from kirak.core.manifest import AIManifest
        m = AIManifest()
        assert not hasattr(m, "openai_model")
        assert not hasattr(m, "gemini_model")
        assert not hasattr(m, "default_service")

    def test_manifest_exposes_default_model(self):
        from kirak.core.manifest import AIManifest
        cfg = AIManifest(default_model="anthropic:claude-sonnet-4-6")
        assert cfg.default_model == "anthropic:claude-sonnet-4-6"


# ---------------------------------------------------------------------------
# AI._get_model
# ---------------------------------------------------------------------------

class TestGetModel:
    def test_params_model_returned(self):
        ai = make_ai()
        assert ai._get_model({"model": "anthropic:claude-sonnet-4-6"}) == "anthropic:claude-sonnet-4-6"

    def test_falls_back_to_config_default(self):
        from kirak.core.manifest import AIManifest
        from kirak.ai.ai import AI
        ai = AI()
        ai._config = AIManifest(default_model="anthropic:claude-haiku-4-5-20251001")
        assert ai._get_model({}) == "anthropic:claude-haiku-4-5-20251001"

    def test_returns_none_when_no_model_configured(self):
        ai = make_ai()
        assert ai._get_model({}) is None

    def test_none_model_falls_back_to_config(self):
        ai = make_ai()
        assert ai._get_model({"model": None}) is None







# ---------------------------------------------------------------------------
# prompt() -- MISSING_MODEL error
# ---------------------------------------------------------------------------

class TestPromptErrors:
    async def test_missing_model_raises_400(self):
        ai = make_ai()
        with pytest.raises(KirakException) as ei:
            await ai.prompt({"prompt": "hello"})
        assert ei.value.status_code == 400
        assert ei.value.code == "MISSING_MODEL"


# ---------------------------------------------------------------------------
# run_agent() -- missing/unknown agent errors
# ---------------------------------------------------------------------------

class TestRunAgentErrors:
    async def test_missing_agent_param_raises_400(self):
        ai = make_ai()
        with pytest.raises(KirakException) as ei:
            await ai.run_agent({"prompt": "hello"})
        assert ei.value.status_code == 400
        assert ei.value.code == "VALIDATION_ERROR"  # agent is required (OPS-VAL)

    async def test_unknown_agent_raises_404(self):
        ai = make_ai()
        with pytest.raises(KirakException) as ei:
            await ai.run_agent({"agent": "nonexistent", "prompt": "hello"})
        assert ei.value.status_code == 404
        assert ei.value.code == "AGENT_NOT_FOUND"


# ---------------------------------------------------------------------------
# run_agent() envelope shape -- uses pydantic-ai test model
# ---------------------------------------------------------------------------

class TestRunAgentEnvelope:
    async def test_run_does_not_store_prompt_text_in_redis(self):
        """Run history lives in kirak.monitoring (no content); nothing writes ai:runs:* anymore."""
        from unittest.mock import patch

        class FakeRedis:
            def __init__(self):
                self.data = {}

            async def set(self, key, value, ex=None):
                self.data[key] = value

            async def get(self, key):
                return self.data.get(key)

        redis = FakeRedis()
        with patch("kirak.core.utils.redis_client.get_redis_client", return_value=redis):
            result = await make_ai_with_agent().run_agent({"agent": "test-agent", "prompt": "secret prompt"})
        assert result["status"] == "success"
        assert not [k for k in redis.data if k.startswith("ai:runs:")]
        assert not any("secret prompt" in str(v) for v in redis.data.values())

    async def test_success_envelope_shape(self):
        result = await make_ai_with_agent().run_agent({"agent": "test-agent", "prompt": "hello"})
        assert result["status"] == "success"
        data = result["data"]
        assert "output" in data
        assert "model" in data
        assert "usage" in data
        assert isinstance(data["trace"], list)

    async def test_model_in_response_matches_defn(self):
        result = await make_ai_with_agent().run_agent({"agent": "test-agent", "prompt": "hi"})
        assert result["data"]["model"] == "test"

    async def test_usage_has_expected_keys(self):
        result = await make_ai_with_agent().run_agent({"agent": "test-agent", "prompt": "hi"})
        usage = result["data"]["usage"]
        assert "input_tokens" in usage
        assert "output_tokens" in usage
        assert "total_tokens" in usage
        assert "thinking_tokens" in usage
        assert "cached_input_tokens" in usage
        assert "requests" in usage
        assert "cost_usd" in usage

    async def test_cost_usd_is_none_for_test_model(self):
        result = await make_ai_with_agent().run_agent({"agent": "test-agent", "prompt": "hi"})
        assert result["data"]["usage"]["cost_usd"] is None



class TestPromptAnswer:
    """A prompt's answer on pydantic-ai's test model; conftest checks it against ai.prompt's declared result."""

    async def test_a_text_answer(self):
        data = (await make_ai().prompt({"prompt": "hi", "model": "test"}))["data"]
        assert isinstance(data["output"], str) and data["model"] == "test"
        assert data["usage"]["total_tokens"] > 0

    async def test_a_structured_answer(self):
        schema = {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}
        data = (await make_ai().prompt({"prompt": "hi", "model": "test", "output_schema": schema}))["data"]
        assert set(data["output"]) == {"city"}


# ---------------------------------------------------------------------------
# Error mapping
# ---------------------------------------------------------------------------

class TestErrorMapping:
    async def test_usage_limit_exceeded_maps_to_429(self, monkeypatch):
        import pydantic_ai

        async def raise_usage_limit(self, *a, **kw):
            raise pydantic_ai.UsageLimitExceeded("quota exceeded")

        monkeypatch.setattr(pydantic_ai.Agent, "run", raise_usage_limit)
        with pytest.raises(KirakException) as ei:
            await make_ai().prompt({"prompt": "hi", "model": "test"})
        assert ei.value.status_code == 429
        assert ei.value.code == "USAGE_LIMIT_EXCEEDED"

    async def test_user_error_maps_to_400(self, monkeypatch):
        import pydantic_ai

        async def raise_user_error(self, *a, **kw):
            raise pydantic_ai.UserError("bad request")

        monkeypatch.setattr(pydantic_ai.Agent, "run", raise_user_error)
        with pytest.raises(KirakException) as ei:
            await make_ai().prompt({"prompt": "hi", "model": "test"})
        assert ei.value.status_code == 400
        assert ei.value.code == "USER_ERROR"

    async def test_unexpected_model_behavior_maps_to_500(self, monkeypatch):
        import pydantic_ai

        async def raise_umb(self, *a, **kw):
            raise pydantic_ai.UnexpectedModelBehavior("weird")

        monkeypatch.setattr(pydantic_ai.Agent, "run", raise_umb)
        with pytest.raises(KirakException) as ei:
            await make_ai().prompt({"prompt": "hi", "model": "test"})
        assert ei.value.status_code == 500
        assert ei.value.code == "UNEXPECTED_MODEL_BEHAVIOR"

    async def test_generic_exception_maps_to_500(self, monkeypatch):
        import pydantic_ai

        async def raise_generic(self, *a, **kw):
            raise RuntimeError("network failure")

        monkeypatch.setattr(pydantic_ai.Agent, "run", raise_generic)
        with pytest.raises(KirakException) as ei:
            await make_ai().prompt({"prompt": "hi", "model": "test"})
        assert ei.value.status_code == 500
        assert ei.value.code == "PROMPT_ERROR"

    async def test_provider_401_maps_to_502_without_leaking_body(self, monkeypatch):
        """A provider 401 with the key echoed in its body: 502, key not leaked."""
        import pydantic_ai
        from pydantic_ai.exceptions import ModelHTTPError

        secret = "sk-REALKEY-should-not-leak"

        async def raise_http(self, *a, **kw):
            raise ModelHTTPError(status_code=401, model_name="test", body=f"bad key {secret}")

        monkeypatch.setattr(pydantic_ai.Agent, "run", raise_http)
        with pytest.raises(KirakException) as ei:
            await make_ai().prompt({"prompt": "hi", "model": "test"})
        assert ei.value.status_code == 502
        assert ei.value.code == "AI_PROVIDER_ERROR"
        assert secret not in ei.value.message

    async def test_provider_timeout_maps_to_504(self, monkeypatch):
        import pydantic_ai
        from pydantic_ai.exceptions import ModelAPIError

        async def raise_timeout(self, *a, **kw):
            exc = ModelAPIError(model_name="test", message="request failed")
            exc.__cause__ = TimeoutError("timed out")
            raise exc

        monkeypatch.setattr(pydantic_ai.Agent, "run", raise_timeout)
        with pytest.raises(KirakException) as ei:
            await make_ai().prompt({"prompt": "hi", "model": "test"})
        assert ei.value.status_code == 504
        assert ei.value.code == "AI_TIMEOUT_ERROR"

    async def test_missing_provider_extra_maps_to_config_error(self, monkeypatch):
        import pydantic_ai

        async def raise_import(self, *a, **kw):
            raise ImportError('pip install "pydantic-ai-slim[anthropic]"')

        monkeypatch.setattr(pydantic_ai.Agent, "run", raise_import)
        with pytest.raises(KirakException) as ei:
            await make_ai().prompt({"prompt": "hi", "model": "test"})
        assert ei.value.code == "AI_CONFIGURATION_ERROR"
        assert 'kirak[ai-anthropic]' in ei.value.message



# ---------------------------------------------------------------------------
# streaming SSE
# ---------------------------------------------------------------------------

async def _collect_sse(gen):
    """Drain an SSE generator and return parsed event dicts."""
    import json as _json
    events = []
    async for chunk in gen:
        if chunk.startswith("data: "):
            events.append(_json.loads(chunk[6:].strip()))
    return events


class TestStreamingSSE:
    def _patch_run_stream(self, monkeypatch, deltas):
        import pydantic_ai

        class FakeUsage:
            input_tokens = 3
            output_tokens = 5
            cache_read_tokens = 2
            details = {"thoughts_tokens": 4}
            cost = None

        class FakeStream:
            async def stream_text(self, delta=False):
                for d in deltas:
                    yield d

            # pydantic-ai StreamedRunResult.usage is a property, not a method.
            @property
            def usage(self):
                return FakeUsage()

            # The final model response: a stream that ran to the provider's final event.
            @property
            def response(self):
                from pydantic_ai.messages import ModelResponse
                return ModelResponse(parts=[], state="complete")

            def all_messages(self):
                return []
            def new_messages(self):
                return []

            async def get_output(self):
                return ""

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                pass

        monkeypatch.setattr(pydantic_ai.Agent, "run_stream", lambda self, *a, **kw: FakeStream())

    async def test_stream_yields_text_deltas(self, monkeypatch):
        self._patch_run_stream(monkeypatch, ["hello ", "world"])
        from kirak.ai.router import _run_agent_stream
        events = await _collect_sse(_run_agent_stream(
            make_ai_with_agent(), {"agent": "test-agent", "prompt": "hi"}))
        assert events[0] == {"type": "text_delta", "content": "hello "}
        assert events[1] == {"type": "text_delta", "content": "world"}

    async def test_stream_ends_with_done(self, monkeypatch):
        self._patch_run_stream(monkeypatch, ["tok"])
        from kirak.ai.router import _run_agent_stream
        events = await _collect_sse(_run_agent_stream(
            make_ai_with_agent(), {"agent": "test-agent", "prompt": "hi"}))
        assert events[-1]["type"] == "done"
        assert "usage" in events[-1]

    async def test_stream_done_usage_fields(self, monkeypatch):
        self._patch_run_stream(monkeypatch, ["x"])
        from kirak.ai.router import _run_agent_stream
        events = await _collect_sse(_run_agent_stream(
            make_ai_with_agent(), {"agent": "test-agent", "prompt": "hi"}))
        done = events[-1]
        assert done["usage"]["input_tokens"] == 3
        assert done["usage"]["output_tokens"] == 5
        assert done["usage"]["thinking_tokens"] == 4
        assert done["usage"]["cached_input_tokens"] == 2
        assert done["usage"]["cost_usd"] is None

    async def test_stream_error_on_exception(self, monkeypatch):
        import pydantic_ai

        class BrokenStream:
            async def stream_text(self, delta=False):
                raise RuntimeError("boom")
                yield

            @property
            def usage(self):
                return None

            def all_messages(self):
                return []
            def new_messages(self):
                return []

            async def get_output(self):
                return ""

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                pass

        monkeypatch.setattr(pydantic_ai.Agent, "run_stream", lambda self, *a, **kw: BrokenStream())
        from kirak.ai.router import _run_agent_stream
        events = await _collect_sse(_run_agent_stream(
            make_ai_with_agent(), {"agent": "test-agent", "prompt": "hi"}))
        assert events[0]["type"] == "error"
        assert "boom" in events[0]["message"]

    async def test_stream_no_deltas_still_sends_done(self, monkeypatch):
        self._patch_run_stream(monkeypatch, [])
        from kirak.ai.router import _run_agent_stream
        events = await _collect_sse(_run_agent_stream(
            make_ai_with_agent(), {"agent": "test-agent", "prompt": "hi"}))
        assert events[-1]["type"] == "done"

    async def test_stream_missing_prompt_yields_error(self, monkeypatch):
        from kirak.ai.router import _run_agent_stream
        events = await _collect_sse(_run_agent_stream(make_ai(), {}))
        assert events[0]["type"] == "error"
        assert "prompt" in events[0]["message"].lower()

    async def test_stream_usage_property_not_called(self, monkeypatch):
        """Regression: StreamedRunResult.usage is a property. Calling it as a
        method raised "'RunUsage' object is not callable", so the stream ended with an
        error event instead of done. The usage object here is deliberately not callable."""
        import pydantic_ai

        class UncallableUsage:
            input_tokens = 1
            output_tokens = 2
            cost = None

            def __call__(self, *a, **kw):
                raise AssertionError("usage must be read as a property, not called")

        class FakeStream:
            async def stream_text(self, delta=False):
                yield "tok"

            @property
            def usage(self):
                return UncallableUsage()

            @property
            def response(self):
                from pydantic_ai.messages import ModelResponse
                return ModelResponse(parts=[], state="complete")

            def all_messages(self):
                return []
            def new_messages(self):
                return []

            async def get_output(self):
                return ""

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                pass

        monkeypatch.setattr(pydantic_ai.Agent, "run_stream", lambda self, *a, **kw: FakeStream())
        from kirak.ai.router import _run_agent_stream
        events = await _collect_sse(_run_agent_stream(
            make_ai_with_agent(), {"agent": "test-agent", "prompt": "hi"}))
        assert events[-1]["type"] == "done"
        assert events[-1]["usage"]["input_tokens"] == 1

    async def test_stream_records_monitoring(self, monkeypatch):
        """Streamed runs are recorded in monitoring: non-streamed runs
        were recorded but streamed ones were not."""
        from types import SimpleNamespace
        self._patch_run_stream(monkeypatch, ["x"])

        runs = []
        ai = make_ai_with_agent()
        ai._kirak_instance = SimpleNamespace(monitoring=SimpleNamespace(
            enqueue_ai_run=lambda row: runs.append(row),
            enqueue_ai_tool_call=lambda row: None,
        ))

        from kirak.ai.router import _run_agent_stream
        await _collect_sse(_run_agent_stream(ai, {"agent": "test-agent", "prompt": "hi"}))

        assert len(runs) == 1
        assert runs[0]["status"] == "completed"
        assert runs[0]["agent_name"] == "test-agent"
        assert runs[0]["input_tokens"] == 3
        assert runs[0]["output_tokens"] == 5

    async def test_stream_records_monitoring_on_error(self, monkeypatch):
        """A failed streamed run is recorded with status failed."""
        import pydantic_ai
        from types import SimpleNamespace

        class BrokenStream:
            async def stream_text(self, delta=False):
                raise RuntimeError("boom")
                yield

            @property
            def usage(self):
                return None

            def all_messages(self):
                return []
            def new_messages(self):
                return []

            async def get_output(self):
                return ""

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                pass

        monkeypatch.setattr(pydantic_ai.Agent, "run_stream", lambda self, *a, **kw: BrokenStream())

        runs = []
        ai = make_ai_with_agent()
        ai._kirak_instance = SimpleNamespace(monitoring=SimpleNamespace(
            enqueue_ai_run=lambda row: runs.append(row),
            enqueue_ai_tool_call=lambda row: None,
        ))

        from kirak.ai.router import _run_agent_stream
        events = await _collect_sse(_run_agent_stream(ai, {"agent": "test-agent", "prompt": "hi"}))

        assert events[-1]["type"] == "error"
        assert len(runs) == 1
        assert runs[0]["status"] == "failed"
        assert runs[0]["error_code"] == "AGENT_ERROR"


# ---------------------------------------------------------------------------
# A failed run records the usage it spent
# ---------------------------------------------------------------------------

def _recording(ai):
    from types import SimpleNamespace
    runs = []
    ai._kirak_instance = SimpleNamespace(monitoring=SimpleNamespace(
        enqueue_ai_run=lambda row: runs.append(row),
        enqueue_ai_tool_call=lambda row: None,
    ))
    return runs


class TestFailedRunUsage:
    async def test_a_run_stopped_by_its_limit_records_what_it_spent(self):
        from pydantic_ai.messages import ModelResponse, ToolCallPart
        from pydantic_ai.models.function import FunctionModel

        def keeps_calling(messages, info):
            return ModelResponse(parts=[ToolCallPart("lookup", {})])

        ai = make_ai_with_agent(max_turns=1)
        runs = _recording(ai)
        with ai._kirak_agents["test-agent"]._agent.override(model=FunctionModel(keeps_calling)):
            with pytest.raises(KirakException) as ei:
                await ai.run_agent({"agent": "test-agent", "prompt": "hi"})
        assert ei.value.code == "USAGE_LIMIT_EXCEEDED"
        assert runs[0]["status"] == "failed" and runs[0]["turns"] == 1
        assert runs[0]["input_tokens"] > 0 and runs[0]["output_tokens"] > 0
        # The caller sees the spend too, for its own budgets (a chat session's total).
        assert ei.value.details["usage"]["requests"] == 1
        assert ei.value.details["usage"]["input_tokens"] == runs[0]["input_tokens"]

    async def test_a_run_that_used_no_tool_returns_its_usage_with_the_error(self):
        ai = make_ai_with_agent(require_tool_use=True)
        with pytest.raises(KirakException) as ei:
            await ai.run_agent({"agent": "test-agent", "prompt": "hi"})
        assert ei.value.code == "TOOL_NOT_USED"
        assert ei.value.details["usage"]["requests"] == 1

    async def test_a_run_refused_before_any_request_records_no_usage(self):
        from pydantic_ai.exceptions import ModelHTTPError
        from pydantic_ai.models.function import FunctionModel

        def unavailable(messages, info):
            raise ModelHTTPError(503, "test", body="busy")

        ai = make_ai_with_agent()
        runs = _recording(ai)
        with ai._kirak_agents["test-agent"]._agent.override(model=FunctionModel(unavailable)):
            with pytest.raises(KirakException) as ei:
                await ai.run_agent({"agent": "test-agent", "prompt": "hi"})
        assert runs[0]["status"] == "failed" and runs[0]["input_tokens"] is None and runs[0]["cost_usd"] is None
        assert "usage" not in ei.value.details

    async def test_a_failed_stream_records_what_it_spent(self):
        from pydantic_ai.models.function import DeltaToolCall, FunctionModel

        async def keeps_calling(messages, info):
            yield {0: DeltaToolCall(name="lookup", json_args="{}")}

        ai = make_ai_with_agent(max_turns=1)
        runs = _recording(ai)
        from kirak.ai.router import _run_agent_stream
        with ai._kirak_agents["test-agent"]._agent.override(model=FunctionModel(stream_function=keeps_calling)):
            events = await _collect_sse(_run_agent_stream(ai, {"agent": "test-agent", "prompt": "hi"}))
        assert events[-1]["type"] == "error"
        assert runs[0]["status"] == "failed" and runs[0]["turns"] == 1
        assert runs[0]["input_tokens"] > 0


# ---------------------------------------------------------------------------
# Extra input_schema body fields forwarded to ctx.deps.context
# ---------------------------------------------------------------------------

class TestInputSchemaFieldsForwardedToContext:
    def _capturing_run(self, captured):
        from kirak.ai.kirak_agent import KirakAgent
        original = KirakAgent.run

        async def _run(self, prompt, deps, **kwargs):
            captured["context"] = deps.context
            return await original(self, prompt, deps, **kwargs)

        return _run

    async def test_extra_field_reaches_context(self, monkeypatch):
        from kirak.ai.kirak_agent import KirakAgent
        captured = {}
        monkeypatch.setattr(KirakAgent, "run", self._capturing_run(captured))
        await make_ai_with_agent().run_agent({"agent": "test-agent", "prompt": "hi", "customer_id": "C1"})
        assert captured["context"] == {"customer_id": "C1"}

    async def test_explicit_context_wins_over_extra_field(self, monkeypatch):
        from kirak.ai.kirak_agent import KirakAgent
        captured = {}
        monkeypatch.setattr(KirakAgent, "run", self._capturing_run(captured))
        await make_ai_with_agent().run_agent({
            "agent": "test-agent", "prompt": "hi",
            "customer_id": "extra",
            "context": {"customer_id": "explicit"},
        })
        assert captured["context"]["customer_id"] == "explicit"

    async def test_own_keys_do_not_leak_into_context(self, monkeypatch):
        from kirak.ai.kirak_agent import KirakAgent
        captured = {}
        monkeypatch.setattr(KirakAgent, "run", self._capturing_run(captured))
        await make_ai_with_agent().run_agent({
            "agent": "test-agent", "prompt": "hi",
            "instructions": "be brief",
            "max_budget_usd": 0.01,
            "customer_id": "C1",
        })
        assert "prompt" not in captured["context"]
        assert "instructions" not in captured["context"]
        assert "max_budget_usd" not in captured["context"]
        assert captured["context"] == {"customer_id": "C1"}

    async def test_no_extra_fields_gives_empty_context(self, monkeypatch):
        from kirak.ai.kirak_agent import KirakAgent
        captured = {}
        monkeypatch.setattr(KirakAgent, "run", self._capturing_run(captured))
        await make_ai_with_agent().run_agent({"agent": "test-agent", "prompt": "hi"})
        assert captured["context"] == {}

    async def test_multiple_extra_fields_all_forwarded(self, monkeypatch):
        from kirak.ai.kirak_agent import KirakAgent
        captured = {}
        monkeypatch.setattr(KirakAgent, "run", self._capturing_run(captured))
        await make_ai_with_agent().run_agent({
            "agent": "test-agent", "prompt": "hi",
            "customer_id": "C1", "order_id": "O99",
        })
        assert captured["context"] == {"customer_id": "C1", "order_id": "O99"}


# ---------------------------------------------------------------------------
# Prompt leaks into input_schema validation body
# ---------------------------------------------------------------------------

class TestCheckInputRunKeys:
    """_run_keys() must strip both 'prompt' and 'message' from the validation body
    so neither triggers a false VALIDATION_ERROR on a strict (additionalProperties: false) schema."""

    def _strict_schema(self):
        return {
            "type": "object",
            "properties": {
                "customer_id": {"type": "string"},
            },
            "required": ["customer_id"],
            "additionalProperties": False,
        }

    def _make_defn(self, schema):
        from kirak.ai.agent_definition import AgentDefinition
        return AgentDefinition(
            name="test", description="", model="test", instructions="",
            tools=[], input_schema=schema, output_schema=None,
        )

    def test_prompt_does_not_leak_into_validation_body(self):
        from kirak.ai.router import _check_input
        defn = self._make_defn(self._strict_schema())
        # Must not raise -- prompt is a run-protocol key and should be stripped.
        _check_input(defn, {"prompt": "hello", "customer_id": "C1"})

    def test_message_does_not_leak_into_validation_body(self):
        from kirak.ai.router import _check_input
        defn = self._make_defn(self._strict_schema())
        # message is the accepted alias for prompt; same rule applies.
        _check_input(defn, {"message": "hello", "customer_id": "C1"})

    def test_message_in_required_does_not_cause_false_failure(self):
        """Schema with 'message' in required used to always fail because message is stripped.
        Input_schema must only describe app fields; run-protocol keys are excluded before
        validation."""
        from kirak.ai.router import _check_input
        from kirak.core.exceptions import KirakException
        # Schema that only declares app-specific fields -- the correct pattern.
        defn = self._make_defn(self._strict_schema())
        # Valid call: no KirakException should be raised.
        _check_input(defn, {"message": "hello", "customer_id": "C1"})

    def test_missing_required_app_field_still_raises(self):
        from kirak.ai.router import _check_input
        from kirak.core.exceptions import KirakException
        defn = self._make_defn(self._strict_schema())
        with pytest.raises(KirakException) as ei:
            _check_input(defn, {"prompt": "hello"})  # customer_id missing
        assert ei.value.status_code == 400
        assert ei.value.code == "VALIDATION_ERROR"

    def test_run_protocol_keys_excluded_from_run_keys(self):
        from kirak.ai.router import _run_keys
        keys = _run_keys()
        assert "prompt" in keys
        assert "message" in keys
        assert "extra_context" in keys
        assert "stream" in keys
        assert "conversation_id" in keys


# ---------------------------------------------------------------------------
# Issue 2 -- native tool schema and description derived from operation spec
# ---------------------------------------------------------------------------

class TestToolInfo:
    def test_module_op_returns_catalog_description(self):
        from kirak.core.tool_declarations import ToolDeclaration, tool_info
        from kirak.catalog.assemble import find_operation
        decl = ToolDeclaration(name="ai_prompt", operation="ai.prompt")
        description, _ = tool_info(decl, {})
        assert description == find_operation("ai.prompt").description

    def test_module_op_returns_typed_schema(self):
        from kirak.core.tool_declarations import ToolDeclaration, tool_info
        from kirak.catalog.assemble import find_operation, params_schema
        decl = ToolDeclaration(name="ai_prompt", operation="ai.prompt")
        _, schema = tool_info(decl, {})
        assert schema == params_schema(find_operation("ai.prompt"))
        assert "properties" in schema
        assert "prompt" in schema["properties"]

    def test_module_op_params_constraints_applied(self):
        from kirak.core.tool_declarations import ToolDeclaration, tool_info
        decl = ToolDeclaration(name="ai_prompt", operation="ai.prompt",
                               params={"prompt": {"minLength": 1}})
        _, schema = tool_info(decl, {})
        assert schema["properties"]["prompt"]["minLength"] == 1

    def test_module_op_description_override_wins(self):
        from kirak.core.tool_declarations import ToolDeclaration, tool_info
        decl = ToolDeclaration(name="ai_prompt", operation="ai.prompt", description="My desc")
        description, _ = tool_info(decl, {})
        assert description == "My desc"

    def test_model_op_uses_model_fields_for_schema(self):
        from kirak.core.tool_declarations import ToolDeclaration, tool_info
        from kirak.core.model_schemas import model_fields, operation_input_schema
        models = {"orders": {"schema": {"status": {"type": "string"}}}}
        decl = ToolDeclaration(name="orders_fetch", operation="orders.fetch")
        _, schema = tool_info(decl, models)
        expected = operation_input_schema(model_fields(models["orders"]), "fetch")
        assert schema == expected

    def test_model_op_description_contains_model_name(self):
        from kirak.core.tool_declarations import ToolDeclaration, tool_info
        models = {"orders": {"schema": {}}}
        decl = ToolDeclaration(name="orders_fetch", operation="orders.fetch")
        description, _ = tool_info(decl, models)
        assert "orders" in description.lower()

    def test_unknown_ref_no_models_returns_fallback(self):
        from kirak.core.tool_declarations import ToolDeclaration, tool_info
        decl = ToolDeclaration(name="unknown_thing", operation="unknown.thing")
        assert tool_info(decl, {}) == ("unknown.thing", {"type": "object"})

    def test_module_op_fixed_keys_excluded_from_schema(self):
        from kirak.core.tool_declarations import ToolDeclaration, tool_info
        from kirak.catalog.assemble import find_operation, params_schema
        decl = ToolDeclaration(
            name="list_commits",
            operation="integrations.get",
            fixed={"integration": "github", "path": "/repos"},
        )
        _, schema = tool_info(decl, {})
        full = params_schema(find_operation("integrations.get"))
        assert "integration" not in schema.get("properties", {})
        assert "path" not in schema.get("properties", {})
        assert "query" in schema.get("properties", {})
        assert len(schema.get("properties", {})) < len(full.get("properties", {}))

    def test_graphql_schema_contains_only_params(self):
        from kirak.core.tool_declarations import ToolDeclaration, tool_info
        decl = ToolDeclaration(
            name="search_orders",
            operation="graphql",
            fixed={"query": "query Orders($status: String) { orders { id } }"},
            params={"status": {"enum": ["pending", "paid"]}},
        )
        _, schema = tool_info(decl, {})
        assert schema == {"type": "object", "properties": {"status": {"enum": ["pending", "paid"]}}}


# ---------------------------------------------------------------------------
# make_native_tool -- fixed merging in the call path
# ---------------------------------------------------------------------------

class TestMakeNativeToolFixed:
    def _make_ctx(self):
        from unittest.mock import MagicMock
        ctx = MagicMock()
        ctx.deps.kirak = MagicMock()
        ctx.deps.current_user = None
        ctx.deps.client_ip = None
        return ctx

    async def test_fixed_merged_for_module_op(self):
        from unittest.mock import patch
        from kirak.core.tool_declarations import ToolDeclaration
        from kirak.ai.native_tools import make_native_tool

        decl = ToolDeclaration(
            name="list_commits",
            operation="integrations.get",
            fixed={"integration": "github", "path": "/repos"},
        )
        fn, _ = make_native_tool(decl, {})
        ctx = self._make_ctx()
        captured = {}

        async def fake_run(kirak, ref, params, user, ip=None):
            captured.update(params or {})
            return {"status": "ok", "data": []}

        with patch("kirak.ai.native_tools.run_operation", side_effect=fake_run):
            await fn(ctx)

        assert captured["integration"] == "github"
        assert captured["path"] == "/repos"

    async def test_model_args_not_overridden_by_fixed(self):
        from unittest.mock import patch
        from kirak.core.tool_declarations import ToolDeclaration
        from kirak.ai.native_tools import make_native_tool

        decl = ToolDeclaration(
            name="list_commits",
            operation="integrations.get",
            fixed={"integration": "github", "path": "/repos"},
        )
        fn, _ = make_native_tool(decl, {})
        ctx = self._make_ctx()
        captured = {}

        async def fake_run(kirak, ref, params, user, ip=None):
            captured.update(params or {})
            return {"status": "ok", "data": []}

        with patch("kirak.ai.native_tools.run_operation", side_effect=fake_run):
            await fn(ctx, query={"per_page": 10})

        assert captured["integration"] == "github"
        assert captured["query"] == {"per_page": 10}

    async def test_graphql_wrapped_with_query_and_variables(self):
        from unittest.mock import patch
        from kirak.core.tool_declarations import ToolDeclaration
        from kirak.ai.native_tools import make_native_tool

        query = "query Orders($status: String) { orders { id } }"
        decl = ToolDeclaration(
            name="search_orders",
            operation="graphql",
            fixed={"query": query},
        )
        fn, _ = make_native_tool(decl, {})
        ctx = self._make_ctx()
        captured = {}

        async def fake_run(kirak, ref, params, user, ip=None):
            captured.update(params or {})
            return {"data": {}}

        with patch("kirak.ai.native_tools.run_operation", side_effect=fake_run):
            await fn(ctx, status="pending")

        assert captured["query"] == query
        assert captured["variables"] == {"status": "pending"}

    async def test_graphql_empty_variables_still_wraps(self):
        from unittest.mock import patch
        from kirak.core.tool_declarations import ToolDeclaration
        from kirak.ai.native_tools import make_native_tool

        query = "query Orders { orders { id } }"
        decl = ToolDeclaration(
            name="all_orders",
            operation="graphql",
            fixed={"query": query},
        )
        fn, _ = make_native_tool(decl, {})
        ctx = self._make_ctx()
        captured = {}

        async def fake_run(kirak, ref, params, user, ip=None):
            captured.update(params or {})
            return {"data": {}}

        with patch("kirak.ai.native_tools.run_operation", side_effect=fake_run):
            await fn(ctx)

        assert captured["query"] == query
        assert captured["variables"] == {}


# ---------------------------------------------------------------------------
# ToolFailure exception
# ---------------------------------------------------------------------------

class TestToolFailure:
    def test_is_ai_exception(self):
        from kirak.ai.exceptions import AIException, ToolFailure
        assert issubclass(ToolFailure, AIException)

    def test_code_and_status(self):
        from kirak.ai.exceptions import ToolFailure
        err = ToolFailure("something went wrong")
        assert err.code == "TOOL_FAILURE"
        assert err.status_code == 500
        assert err.message == "something went wrong"

    def test_to_model_retry_returns_model_retry(self):
        from kirak.ai.exceptions import ToolFailure
        from pydantic_ai import ModelRetry
        err = ToolFailure("recoverable error")
        retry = err.to_model_retry()
        assert isinstance(retry, ModelRetry)
        assert str(retry.message) == "recoverable error"



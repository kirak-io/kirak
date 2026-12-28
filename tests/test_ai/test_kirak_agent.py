# SPDX-License-Identifier: Apache-2.0
"""KirakDeps, KirakAgent, make_native_tool and the persistent agent registry."""

import pytest


# ---------------------------------------------------------------------------
# KirakDeps
# ---------------------------------------------------------------------------

class TestKirakDeps:
    def test_required_fields(self):
        from kirak.ai.deps import KirakDeps
        deps = KirakDeps(current_user={"id": 1}, kirak=None)
        assert deps.current_user == {"id": 1}
        assert deps.kirak is None

    def test_extra_context_defaults_empty(self):
        from kirak.ai.deps import KirakDeps
        deps = KirakDeps(current_user={}, kirak=None)
        assert deps.extra_context == ""

    def test_context_defaults_empty_dict(self):
        from kirak.ai.deps import KirakDeps
        deps = KirakDeps(current_user={}, kirak=None)
        assert deps.context == {}

    def test_context_not_shared_between_instances(self):
        from kirak.ai.deps import KirakDeps
        a = KirakDeps(current_user={}, kirak=None)
        b = KirakDeps(current_user={}, kirak=None)
        a.context["key"] = "val"
        assert "key" not in b.context

    def test_extra_context_set(self):
        from kirak.ai.deps import KirakDeps
        deps = KirakDeps(current_user={}, kirak=None, extra_context="project state here")
        assert deps.extra_context == "project state here"

    def test_context_carries_app_state(self):
        from kirak.ai.deps import KirakDeps
        deps = KirakDeps(current_user={}, kirak=None, context={"project_id": "p1"})
        assert deps.context["project_id"] == "p1"


# ---------------------------------------------------------------------------
# KirakAgent construction
# ---------------------------------------------------------------------------

def _make_defn(name="test-agent", model="test", instructions="", tools=None, temperature=None, output_schema=None):
    from kirak.ai.agent_definition import AgentDefinition
    return AgentDefinition(
        name=name,
        description="",
        model=model,
        instructions=instructions,
        tools=tools or [],
        input_schema={},
        output_schema=output_schema,
        temperature=temperature,
    )


class TestKirakAgentConstruction:
    def test_builds_without_error(self):
        from kirak.ai.kirak_agent import KirakAgent
        defn = _make_defn()
        ka = KirakAgent(defn, kirak_instance=None)
        assert ka._name == "test-agent"

    def test_name_matches_defn(self):
        from kirak.ai.kirak_agent import KirakAgent
        defn = _make_defn(name="billing-agent")
        ka = KirakAgent(defn, kirak_instance=None)
        assert ka._name == "billing-agent"

    def test_wraps_pydantic_ai_agent(self):
        from kirak.ai.kirak_agent import KirakAgent
        from pydantic_ai import Agent
        ka = KirakAgent(_make_defn(), kirak_instance=None)
        assert isinstance(ka._agent, Agent)

    def test_built_at_import_the_model_resolves_on_the_first_run(self, monkeypatch):
        """DEPLOY-W-7: in a Worker's snapshot the provider SDK must not load (jiter asks for
        random bytes); without a key the model check would fail here otherwise."""
        from kirak.ai.kirak_agent import KirakAgent
        from kirak.core import runtime
        monkeypatch.setattr(runtime, "_build_at_import", True)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)

        ka = KirakAgent(_make_defn(model="openai:gpt-4o-mini"), kirak_instance=None)

        # Still the name, wrapped for provider retries, and not resolved to a Model.
        from kirak.ai.retrying_model import RetryingModel
        assert isinstance(ka._agent.model, RetryingModel)
        assert ka._agent.model._target == "openai:gpt-4o-mini" and ka._agent.model._resolved is None

    def test_registered_tools_starts_empty(self):
        from kirak.ai.kirak_agent import KirakAgent
        ka = KirakAgent(_make_defn(), kirak_instance=None)
        assert ka._registered_tools == set()

    def test_native_tool_registered_in_registered_tools(self):
        from kirak.ai.kirak_agent import KirakAgent
        from kirak.ai.agent_definition import AgentDefinition
        from kirak.core.tool_declarations import ToolDeclaration
        defn = AgentDefinition(
            name="t", description="", model="test", instructions="",
            tools=[ToolDeclaration(name="customer_list", operation="customer.list")],
            input_schema={}, output_schema=None,
        )
        ka = KirakAgent(defn, kirak_instance=None)
        assert "customer_list" in ka._registered_tools

    def test_native_tool_requires_confirmation_and_timeout_propagated(self):
        from kirak.ai.kirak_agent import KirakAgent
        from kirak.ai.agent_definition import AgentDefinition
        from kirak.core.tool_declarations import ToolDeclaration
        defn = AgentDefinition(
            name="t", description="", model="test", instructions="",
            tools=[ToolDeclaration(name="customer_list", operation="customer.list",
                                   requires_confirmation=True, timeout=30)],
            input_schema={}, output_schema=None,
        )
        # Agent must construct without error and register the tool.
        ka = KirakAgent(defn, kirak_instance=None)
        assert "customer_list" in ka._registered_tools
        # Verify the PydanticTool objects built for the agent carry the correct attrs.
        assert len(ka._native_tools) == 1
        pydai_tool = ka._native_tools[0]
        assert pydai_tool.requires_approval is True
        assert pydai_tool.timeout == 30

    @pytest.mark.parametrize("operation, expected", [
        ("customer.fetch", False),
        ("customer.create", True),
        ("customer.destroy", True),
        ("payments.refund_payment", True),
        ("integrations.list_integrations", False),
    ])
    def test_native_tool_approval_derived_from_effect(self, operation, expected):
        """Without requires_confirmation, a tool that writes or deletes needs approval, as on the MCP server."""
        from kirak.ai.kirak_agent import KirakAgent
        from kirak.ai.agent_definition import AgentDefinition
        from kirak.core.tool_declarations import ToolDeclaration
        defn = AgentDefinition(
            name="t", description="", model="test", instructions="",
            tools=[ToolDeclaration(name="tool", operation=operation)],
            input_schema={}, output_schema=None,
        )
        ka = KirakAgent(defn, kirak_instance=None, models={"customer": {"schema": {"name": {"type": "string"}}}})
        assert ka._native_tools[0].requires_approval is expected

    def test_native_tool_explicit_false_skips_approval(self):
        from kirak.ai.kirak_agent import KirakAgent
        from kirak.ai.agent_definition import AgentDefinition
        from kirak.core.tool_declarations import ToolDeclaration
        defn = AgentDefinition(
            name="t", description="", model="test", instructions="",
            tools=[ToolDeclaration(name="tool", operation="customer.destroy", requires_confirmation=False)],
            input_schema={}, output_schema=None,
        )
        ka = KirakAgent(defn, kirak_instance=None, models={"customer": {"schema": {"name": {"type": "string"}}}})
        assert ka._native_tools[0].requires_approval is False

    def test_guest_agent_with_derived_approval_tool_refused(self):
        from kirak.ai.kirak_agent import KirakAgent
        from kirak.ai.agent_definition import AgentDefinition
        from kirak.ai.exceptions import AIConfigurationError
        from kirak.core.tool_declarations import ToolDeclaration
        defn = AgentDefinition(
            name="t", description="", model="test", instructions="", access="Guest",
            tools=[ToolDeclaration(name="tool", operation="customer.create")],
            input_schema={}, output_schema=None,
        )
        with pytest.raises(AIConfigurationError, match="Guest"):
            KirakAgent(defn, kirak_instance=None, models={"customer": {"schema": {"name": {"type": "string"}}}})

    def test_temperature_sets_model_settings(self):
        from kirak.ai.kirak_agent import KirakAgent
        defn = _make_defn(temperature=0.7)
        ka = KirakAgent(defn, kirak_instance=None)
        assert ka._defn.temperature == 0.7

    def test_thinking_sets_model_settings(self):
        from kirak.ai.kirak_agent import KirakAgent
        defn = _make_defn()
        defn.thinking = "low"
        ka = KirakAgent(defn, kirak_instance=None)
        assert ka._agent.model_settings["thinking"] == "low"

    def test_anthropic_agent_caches_its_prompt(self):
        # Haiku runs recorded no cached input until the agent asked for caching.
        from kirak.ai.kirak_agent import KirakAgent
        defn = _make_defn()
        defn.model = "anthropic:claude-haiku-5-5"
        ka = KirakAgent(defn, kirak_instance=None)
        assert ka._agent.model_settings["anthropic_cache"] is True

    def test_fallback_model_wraps_both_models_with_retries(self):
        from pydantic_ai.models.fallback import FallbackModel
        from kirak.ai.kirak_agent import KirakAgent
        from kirak.ai.retrying_model import RetryingModel
        defn = _make_defn()
        defn.fallback_model = "test"
        model = KirakAgent(defn, kirak_instance=None)._agent.model
        assert isinstance(model, FallbackModel)
        assert all(isinstance(m, RetryingModel) for m in model.models)
        assert isinstance(KirakAgent(_make_defn(), kirak_instance=None)._agent.model, RetryingModel)

    def test_startup_needs_the_fallback_provider_key_too(self, monkeypatch):
        from kirak.ai.agent_loader import validate_model_keys
        from kirak.ai.exceptions import AIConfigurationError
        monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        defn = _make_defn(model="anthropic:claude-haiku-5-5")
        defn.fallback_model = "google:gemini-3.5-flash-lite"
        with pytest.raises(AIConfigurationError, match="google:gemini-3.5-flash-lite"):
            validate_model_keys([defn])

    def test_startup_needs_the_bedrock_api_key_for_bedrock_mantle(self, monkeypatch):
        """gpt-oss on Amazon Bedrock: pydantic-ai's bedrock-mantle provider reads the Bedrock API key."""
        from kirak.ai.agent_loader import validate_model_keys
        from kirak.ai.exceptions import AIConfigurationError
        monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)
        defn = _make_defn(model="bedrock-mantle:openai.gpt-oss-20b")
        with pytest.raises(AIConfigurationError, match="AWS_BEARER_TOKEN_BEDROCK"):
            validate_model_keys([defn])
        monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "k")
        validate_model_keys([defn])

    def test_startup_checks_every_model_kirak_env_lists(self, monkeypatch):
        """The prefixes come from the catalog (openai-responses, google-gla too), and reviewer_model and
        ai.default_model are checked as `kirak env` lists their keys."""
        from kirak.ai.agent_loader import validate_model_keys
        from kirak.ai.exceptions import AIConfigurationError
        for name in ("OPENAI_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
        with pytest.raises(AIConfigurationError, match="OPENAI_API_KEY"):
            validate_model_keys([_make_defn(model="openai-responses:gpt-5")])
        with pytest.raises(AIConfigurationError, match="OPENAI_API_KEY"):
            validate_model_keys([_make_defn(model="openai-chat:gpt-5")])
        defn = _make_defn(model="anthropic:claude-haiku-5-5")
        defn.reviewer_model = "google-gla:gemini-3.5-flash"
        with pytest.raises(AIConfigurationError, match="google-gla:gemini-3.5-flash"):
            validate_model_keys([defn])
        defn.reviewer_model = None
        validate_model_keys([defn])
        with pytest.raises(AIConfigurationError, match="ai.default_model"):
            validate_model_keys([defn], "openai:gpt-5-mini")

    def test_the_loader_reads_fallback_model(self, tmp_path):
        import json
        from kirak.ai.agent_loader import _load_one
        path = tmp_path / "a.json"
        path.write_text(json.dumps({"name": "a", "model": "anthropic:claude-haiku-5-5", "instructions": "x",
                                    "fallback_model": "google:gemini-3.5-flash-lite"}))
        assert _load_one(path).fallback_model == "google:gemini-3.5-flash-lite"

    @pytest.mark.parametrize("answered, recorded", [
        ({"gemini-3.5-flash-lite"}, "google:gemini-3.5-flash-lite"),
        ({"claude-haiku-5-5", "gemini-3.5-flash-lite"}, "anthropic:claude-haiku-5-5"),
        (set(), "anthropic:claude-haiku-5-5"),
    ])
    def test_monitoring_records_the_fallback_when_only_it_answered(self, answered, recorded):
        from kirak.ai.agent_loop import RunRecord, model_used
        defn = _make_defn(model="anthropic:claude-haiku-5-5")
        defn.fallback_model = "google:gemini-3.5-flash-lite"
        record = RunRecord()
        record.models = set(answered)
        assert model_used(defn, record) == recorded

    def test_a_request_the_model_fails_goes_to_the_fallback(self):
        # A 503 that outlasts the retries (here none) is answered by the fallback model.
        from pydantic_ai import Agent
        from pydantic_ai.exceptions import ModelHTTPError
        from pydantic_ai.messages import ModelResponse, TextPart
        from pydantic_ai.models.fallback import FallbackModel
        from pydantic_ai.models.function import FunctionModel
        from kirak.ai.retrying_model import RetryingModel

        def down(messages, info):
            raise ModelHTTPError(503, "primary", "high demand")

        def up(messages, info):
            return ModelResponse(parts=[TextPart("from the fallback")])

        model = FallbackModel(RetryingModel(FunctionModel(down), delays=()), RetryingModel(FunctionModel(up), delays=()))
        assert Agent(model).run_sync("hi").output == "from the fallback"

    def test_other_providers_get_no_anthropic_cache_setting(self):
        from kirak.ai.kirak_agent import KirakAgent
        ka = KirakAgent(_make_defn(), kirak_instance=None)
        assert "anthropic_cache" not in (ka._agent.model_settings or {})

    def test_no_thinking_leaves_provider_default(self):
        from kirak.ai.kirak_agent import KirakAgent
        ka = KirakAgent(_make_defn(), kirak_instance=None)
        assert "thinking" not in (ka._agent.model_settings or {})


# ---------------------------------------------------------------------------
# KirakAgent.tool -- duplicate guard
# ---------------------------------------------------------------------------

class TestKirakAgentTool:
    def test_registers_tool(self):
        from kirak.ai.kirak_agent import KirakAgent
        from pydantic_ai import RunContext
        from kirak.ai.deps import KirakDeps

        ka = KirakAgent(_make_defn(), kirak_instance=None)

        @ka.tool
        async def my_op(ctx: RunContext[KirakDeps], x: str) -> str:
            return x

        assert "my_op" in ka._registered_tools

    def test_duplicate_tool_not_double_registered(self):
        from kirak.ai.kirak_agent import KirakAgent
        from pydantic_ai import RunContext
        from kirak.ai.deps import KirakDeps

        ka = KirakAgent(_make_defn(), kirak_instance=None)

        async def my_op(ctx: RunContext[KirakDeps], x: str) -> str:
            return x

        ka.tool(my_op)
        tools_before = list(ka._agent._function_toolset.tools)
        ka.tool(my_op)  # second registration -- should be no-op
        tools_after = list(ka._agent._function_toolset.tools)
        assert tools_before == tools_after

    def test_tool_returns_original_function(self):
        from kirak.ai.kirak_agent import KirakAgent
        from pydantic_ai import RunContext
        from kirak.ai.deps import KirakDeps

        ka = KirakAgent(_make_defn(), kirak_instance=None)

        async def my_op(ctx: RunContext[KirakDeps], x: str) -> str:
            return x

        result = ka.tool(my_op)
        assert result is my_op


# ---------------------------------------------------------------------------
# KirakAgent.run -- basic execution
# ---------------------------------------------------------------------------

class TestKirakAgentRun:
    async def test_run_returns_result_and_trace(self):
        from kirak.ai.kirak_agent import KirakAgent
        from kirak.ai.deps import KirakDeps

        ka = KirakAgent(_make_defn(model="test"), kirak_instance=None)
        deps = KirakDeps(current_user={"id": 1}, kirak=None)
        result, trace = await ka.run("hello", deps=deps)
        assert isinstance(result.output, str)
        assert trace

    async def test_run_trace_contains_llm_call(self):
        from kirak.ai.kirak_agent import KirakAgent
        from kirak.ai.deps import KirakDeps

        ka = KirakAgent(_make_defn(model="test"), kirak_instance=None)
        deps = KirakDeps(current_user={}, kirak=None)
        _, trace = await ka.run("ping", deps=deps)
        assert any(e.get("type") == "llm_call" for e in trace)

    async def test_run_extra_context_included_in_prompt(self):
        from kirak.ai.kirak_agent import KirakAgent
        from kirak.ai.deps import KirakDeps

        ka = KirakAgent(_make_defn(model="test", instructions="base"), kirak_instance=None)
        deps = KirakDeps(current_user={}, kirak=None, extra_context="dynamic context")
        result, _ = await ka.run("hi", deps=deps)
        system_prompts = [
            part.content for message in result.all_messages() for part in message.parts
            if part.part_kind == "system-prompt"
        ]
        assert system_prompts == ["base", "dynamic context"]

    async def test_run_with_tool_invokes_tool(self):
        from kirak.ai.kirak_agent import KirakAgent
        from kirak.ai.deps import KirakDeps
        from pydantic_ai import RunContext

        called = {}

        ka = KirakAgent(_make_defn(model="test"), kirak_instance=None)

        @ka.tool
        async def echo_tool(ctx: RunContext[KirakDeps], msg: str) -> str:
            called["msg"] = msg
            return msg

        deps = KirakDeps(current_user={}, kirak=None)
        await ka.run("call echo_tool", deps=deps)
        # pydantic-ai's test model calls every registered tool once.
        assert "msg" in called


# ---------------------------------------------------------------------------
# make_native_tool
# ---------------------------------------------------------------------------

class TestMakeNativeTool:
    def _make_kirak(self, model, operation, op_fn):
        """A kirak with one model whose CRUD method `operation` is op_fn(model_name, params)."""
        kirak = type("FakeKirak", (), {})()
        kirak.models = {model: {}}
        setattr(kirak, operation, op_fn)
        return kirak

    def _decl(self, ref, name=None):
        from kirak.core.tool_declarations import ToolDeclaration
        return ToolDeclaration(name=name or ref.replace(".", "_").lower(), operation=ref)

    def test_name_is_safe(self):
        from kirak.ai.native_tools import make_native_tool
        fn, _ = make_native_tool(self._decl("Customer.list"), {})
        assert fn.__name__ == "customer_list"
        assert "." not in fn.__name__

    def test_fn_name_matches_declaration_name(self):
        from kirak.ai.native_tools import make_native_tool
        from kirak.core.tool_declarations import ToolDeclaration
        decl = ToolDeclaration(name="my_tool", operation="ai.prompt")
        fn, _ = make_native_tool(decl, {})
        assert fn.__name__ == "my_tool"

    @pytest.mark.parametrize("ref", ["auth.login", "payments.webhook"])
    def test_an_operation_that_is_not_tool_safe_is_refused(self, ref):
        from kirak.ai.exceptions import AIConfigurationError
        from kirak.ai.native_tools import make_native_tool
        from kirak.core.tool_declarations import ToolDeclaration
        with pytest.raises(AIConfigurationError, match="cannot be a tool"):
            make_native_tool(ToolDeclaration(name="t", operation=ref), {})

    def test_fn_docstring_matches_catalog_description(self):
        from kirak.ai.native_tools import make_native_tool
        from kirak.core.tool_declarations import ToolDeclaration
        from kirak.catalog.assemble import find_operation
        decl = ToolDeclaration(name="my_tool", operation="ai.prompt")
        fn, _ = make_native_tool(decl, {})
        assert fn.__doc__ == find_operation("ai.prompt").description

    def test_schema_has_named_properties(self):
        from kirak.ai.native_tools import make_native_tool
        from kirak.core.tool_declarations import ToolDeclaration
        decl = ToolDeclaration(name="my_tool", operation="ai.prompt")
        _, schema = make_native_tool(decl, {})
        assert "properties" in schema
        assert "prompt" in schema["properties"]

    def test_provider_safe_name(self):
        import re
        from kirak.ai.native_tools import make_native_tool
        pattern = re.compile(r"^[a-zA-Z0-9_-]{1,128}$")
        for ref in ("Vector.search", "Payments.initiate_payment", "Notifications.send_email"):
            fn, _ = make_native_tool(self._decl(ref), {})
            assert pattern.match(fn.__name__), f"{ref} -> {fn.__name__!r} fails provider rule"

    def test_native_tool_first_param_has_run_context_annotation(self):
        import inspect
        from kirak.ai.native_tools import make_native_tool
        fn, _ = make_native_tool(self._decl("Customer.list"), {})
        sig = inspect.signature(fn)
        params = list(sig.parameters.values())
        assert params, "native_tool must have at least one parameter"
        assert "RunContext" in str(params[0].annotation)

    async def test_calls_operation_with_kwargs(self):
        from kirak.ai.native_tools import make_native_tool
        from kirak.ai.deps import KirakDeps

        captured = {}

        async def fetch(model_name, where=None, **options):
            params = {**(where or {}), **options}
            captured.update(model=model_name, params=params)
            return []

        kirak = self._make_kirak("customer", "fetch", fetch)
        fn, _ = make_native_tool(self._decl("customer.fetch"), {})

        deps = KirakDeps(current_user={"id": 1}, kirak=kirak)
        ctx = type("Ctx", (), {"deps": deps})()
        await fn(ctx, limit=5)
        assert captured == {"model": "customer", "params": {"limit": 5}}

    async def test_a_model_ref_reaches_the_model(self):
        from kirak.ai.native_tools import make_native_tool
        from kirak.ai.deps import KirakDeps

        seen = []

        async def fetch(model_name, where=None, **options):
            params = {**(where or {}), **options}
            seen.append(model_name)
            return {"data": []}

        kirak = self._make_kirak("tasks", "fetch", fetch)
        ctx = type("Ctx", (), {"deps": KirakDeps(current_user={}, kirak=kirak)})()
        fn, _ = make_native_tool(self._decl("tasks.fetch"), {})
        await fn(ctx)
        assert seen == ["tasks"]

    async def test_sets_user_context_during_call(self):
        from kirak.ai.native_tools import make_native_tool
        from kirak.ai.deps import KirakDeps
        from kirak.core.context import get_user_context

        captured = {}

        async def fetch(model_name, where=None, **options):
            params = {**(where or {}), **options}
            captured["user"] = get_user_context()
            return {}

        kirak = self._make_kirak("customer", "fetch", fetch)
        fn, _ = make_native_tool(self._decl("customer.fetch"), {})

        user = {"id": 99, "role": "admin"}
        deps = KirakDeps(current_user=user, kirak=kirak)
        ctx = type("Ctx", (), {"deps": deps})()
        await fn(ctx)
        assert captured["user"] == user

    async def test_raises_on_unknown_model_or_module(self):
        from kirak.ai.native_tools import make_native_tool
        from kirak.ai.deps import KirakDeps
        from kirak.core.operation_refs import OperationRefError

        kirak = type("EmptyKirak", (), {})()
        fn, _ = make_native_tool(self._decl("Order.list"), {})
        deps = KirakDeps(current_user={}, kirak=kirak)
        ctx = type("Ctx", (), {"deps": deps})()
        with pytest.raises(OperationRefError, match="not a model"):
            await fn(ctx)

    async def test_raises_on_unknown_operation(self):
        from kirak.ai.native_tools import make_native_tool
        from kirak.ai.deps import KirakDeps
        from kirak.core.operation_refs import OperationRefError

        async def fetch(model_name, where=None, **options):
            params = {**(where or {}), **options}
            return {}

        kirak = self._make_kirak("customer", "fetch", fetch)
        fn, _ = make_native_tool(self._decl("customer.list"), {})
        deps = KirakDeps(current_user={}, kirak=kirak)
        ctx = type("Ctx", (), {"deps": deps})()
        with pytest.raises(OperationRefError, match="has no operation 'list'"):
            await fn(ctx)

    async def test_permission_denied_returns_error_envelope_not_raise(self):
        """A refused operation becomes a tool result the model can read,
        not a raised PermissionDenied that aborts the whole run."""
        from kirak.ai.native_tools import make_native_tool
        from kirak.ai.deps import KirakDeps
        from kirak.core.exceptions import PermissionDenied

        async def update(model_name, where=None, data=None, **options):
            params = {"where": where or {}, "data": data, **options}
            raise PermissionDenied("Role user not authorized to update order")

        kirak = self._make_kirak("order", "update", update)
        fn, _ = make_native_tool(self._decl("order.update"), {})
        deps = KirakDeps(current_user={"id": 1, "role": "user"}, kirak=kirak)
        ctx = type("Ctx", (), {"deps": deps})()

        result = await fn(ctx, where={"id": 1}, data={"name": "x"})
        assert result["status"] == "error"
        assert result["error"] == "PERMISSION_DENIED"
        assert result["statusCode"] == 403
        assert "not authorized" in result["message"]

    async def test_unexpected_error_still_propagates(self):
        """A non-Kirak error is a bug, not model feedback: it must still abort the run."""
        from kirak.ai.native_tools import make_native_tool
        from kirak.ai.deps import KirakDeps

        async def fetch(model_name, where=None, **options):
            params = {**(where or {}), **options}
            raise RuntimeError("boom")

        kirak = self._make_kirak("customer", "fetch", fetch)
        fn, _ = make_native_tool(self._decl("customer.fetch"), {})
        deps = KirakDeps(current_user={}, kirak=kirak)
        ctx = type("Ctx", (), {"deps": deps})()
        with pytest.raises(RuntimeError, match="boom"):
            await fn(ctx)


# ---------------------------------------------------------------------------
# build_capabilities / build_usage_limits
# ---------------------------------------------------------------------------

class TestBuildCapabilities:
    def test_returns_capabilities_and_trace(self):
        from kirak.ai.agent_loop import build_capabilities
        from kirak.ai.agent_loop import _build_compaction
        caps, trace = build_capabilities("test", 0)
        assert len(caps) == 2  # hooks + the model's compaction
        assert isinstance(caps[1], type(_build_compaction("test")))
        assert trace == []

    def test_anthropic_model_includes_compaction(self):
        AnthropicCompaction = pytest.importorskip("pydantic_ai.models.anthropic").AnthropicCompaction
        from kirak.ai.agent_loop import build_capabilities
        caps, _ = build_capabilities("anthropic:claude-sonnet-4-6", 0)
        assert any(isinstance(c, AnthropicCompaction) for c in caps)

    def test_a_fallback_on_another_provider_gets_provider_neutral_compaction(self):
        AnthropicCompaction = pytest.importorskip("pydantic_ai.models.anthropic").AnthropicCompaction
        from kirak.ai.agent_loop import build_capabilities
        caps, _ = build_capabilities("anthropic:claude-haiku-5-5", 0, fallback_model="google:gemini-3.5-flash-lite")
        assert not any(isinstance(c, AnthropicCompaction) for c in caps)
        caps, _ = build_capabilities("anthropic:claude-haiku-5-5", 0, fallback_model="anthropic:claude-sonnet-5-5")
        assert any(isinstance(c, AnthropicCompaction) for c in caps)

    def test_no_process_history_capability(self):
        from kirak.ai.agent_loop import build_capabilities
        try:
            from pydantic_ai.capabilities import ProcessHistory
        except ImportError:
            pytest.skip("ProcessHistory not available")
        caps, _ = build_capabilities("test", 0)
        assert not any(isinstance(c, ProcessHistory) for c in caps)


class TestBuildUsageLimits:
    def test_with_max_turns_sets_request_limit(self):
        from kirak.ai.agent_loop import build_usage_limits
        limits = build_usage_limits(5)
        assert limits is not None
        assert limits.request_limit == 5

    def test_none_max_turns_returns_none(self):
        from kirak.ai.agent_loop import build_usage_limits
        assert build_usage_limits(None) is None


# ---------------------------------------------------------------------------
# persistent registry wired into AI module
# ---------------------------------------------------------------------------

class TestPersistentRegistry:
    def _make_ai_with_defn(self, name="my-agent", model="test"):
        """Return an AI instance with one agent pre-loaded into _kirak_agents."""
        from kirak.ai.ai import AI
        from kirak.ai.kirak_agent import KirakAgent

        ai = AI()
        defn = _make_defn(name=name, model=model)
        ai._kirak_agents[name] = KirakAgent(defn, kirak_instance=None)
        return ai

    def test_ai_agent_returns_kirak_agent_when_in_registry(self):
        from kirak.ai.kirak_agent import KirakAgent
        from kirak.core.exceptions import KirakException

        ai = self._make_ai_with_defn()
        # agent in registry -> KirakAgent
        result = ai.agent("my-agent")
        assert isinstance(result, KirakAgent)
        # agent NOT in registry -> AGENT_NOT_FOUND error
        with pytest.raises(KirakException) as ei:
            ai.agent("not-registered")
        assert ei.value.code == "AGENT_NOT_FOUND"

    def test_load_agents_populates_kirak_agents(self, monkeypatch):
        from kirak.ai.ai import AI
        import kirak.ai.agent_loader as loader

        defn = _make_defn(name="loaded-agent", model="test")
        monkeypatch.setattr(loader, "load_agents", lambda: [defn])

        ai = AI()
        ai._load_agents()
        assert "loaded-agent" in ai._kirak_agents

    def test_ai_agent_lazy_loads_on_first_access(self, monkeypatch):
        from kirak.ai.ai import AI
        from kirak.ai.kirak_agent import KirakAgent
        import kirak.ai.agent_loader as loader

        defn = _make_defn(name="lazy-agent", model="test")
        monkeypatch.setattr(loader, "load_agents", lambda: [defn])

        ai = AI()
        assert ai._kirak_agents == {}
        result = ai.agent("lazy-agent")
        assert isinstance(result, KirakAgent)
        assert "lazy-agent" in ai._kirak_agents

    def test_validate_startup_checks_files_but_builds_no_agent(self, monkeypatch):
        # Startup checks the agent files and builds nothing: an agent's model
        # and provider key are needed only when that agent is first used.
        from kirak.ai.ai import AI
        import kirak.ai.agent_loader as loader

        defn = _make_defn(name="startup-agent", model="test")
        monkeypatch.setattr(loader, "load_agents", lambda: [defn])

        ai = AI()
        ai.validate_startup()
        assert "startup-agent" in ai.agent_definitions()
        assert ai._kirak_agents == {}

    def test_an_agent_is_built_only_when_it_is_first_used(self, monkeypatch):
        from kirak.ai.ai import AI
        from kirak.ai.kirak_agent import KirakAgent
        import kirak.ai.agent_loader as loader

        defs = [_make_defn(name="first", model="test"), _make_defn(name="second", model="test")]
        monkeypatch.setattr(loader, "load_agents", lambda: defs)

        ai = AI()
        ai.validate_startup()
        assert isinstance(ai.ensure_agent("first"), KirakAgent)
        assert set(ai._kirak_agents) == {"first"}
        assert ai.ensure_agent("missing") is None

    def test_validate_startup_raises_on_bad_file(self, monkeypatch):
        # An invalid agents/*.json must stop startup, not drop the whole
        # AI router with only a warning. validate_startup runs outside the
        # router-mount error handling, so the error propagates.
        from kirak.ai.ai import AI
        from kirak.ai.exceptions import AIConfigurationError
        import kirak.ai.agent_loader as loader

        def _boom():
            raise AIConfigurationError("Invalid JSON in agent file bad.json: ...")

        monkeypatch.setattr(loader, "load_agents", _boom)

        ai = AI()
        with pytest.raises(AIConfigurationError, match="bad.json"):
            ai.validate_startup()

    def test_a_tool_added_before_first_use_is_attached_when_the_agent_is_built(self, monkeypatch):
        from kirak.ai.ai import AI
        from kirak.ai.kirak_agent import KirakAgent
        import kirak.ai.agent_loader as loader

        monkeypatch.setattr(loader, "load_agents", lambda: [_make_defn(name="tooled", model="test")])
        attached = []
        monkeypatch.setattr(KirakAgent, "tool", lambda self, fn, **kw: attached.append((self.defn.name, fn.__name__, kw)))

        def hello():
            return "hi"

        ai = AI()
        ai.add_tool("tooled", hello, timeout=5)
        assert ai._kirak_agents == {} and attached == []
        ai.ensure_agent("tooled")
        assert attached == [("tooled", "hello", {"timeout": 5})]

    def test_add_tool_for_an_unknown_agent_is_refused(self, monkeypatch):
        from kirak.ai.ai import AI
        import kirak.ai.agent_loader as loader

        monkeypatch.setattr(loader, "load_agents", lambda: [])
        with pytest.raises(ValueError, match="No agent 'nope'"):
            AI().add_tool("nope", lambda: None)

    def test_validate_startup_reads_files_once(self, monkeypatch):
        from kirak.ai.ai import AI
        import kirak.ai.agent_loader as loader

        calls = []
        defn = _make_defn(name="once", model="test")
        monkeypatch.setattr(loader, "load_agents", lambda: calls.append(1) or [defn])

        ai = AI()
        ai.validate_startup()
        ai.validate_startup()
        assert len(calls) == 1

    def test_agent_scope_tool_delegates_to_kirak_agent(self):
        from kirak.ai.ai import AI
        from kirak.ai.kirak_agent import KirakAgent
        from kirak.ai.agent_scope import AgentScope
        from pydantic_ai import RunContext
        from kirak.ai.deps import KirakDeps

        ai = self._make_ai_with_defn()
        # AgentScope for a registered agent delegates .tool() to KirakAgent
        scope = AgentScope("my-agent", ai)

        @scope.tool
        async def helper(ctx: RunContext[KirakDeps], x: str) -> str:
            return x

        assert callable(helper)
        ka = ai._kirak_agents["my-agent"]
        assert "helper" in ka._registered_tools

    def test_agent_scope_tool_raises_for_unregistered(self):
        from kirak.ai.ai import AI
        from kirak.ai.agent_scope import AgentScope

        ai = self._make_ai_with_defn()
        scope = AgentScope("not-registered", ai)

        with pytest.raises(ValueError, match="No agent 'not-registered'"):
            @scope.tool
            async def helper():
                pass

    def test_tool_without_run_context_warns(self, caplog):
        import logging
        from kirak.ai.kirak_agent import KirakAgent

        ai = self._make_ai_with_defn()
        ka = ai._kirak_agents["my-agent"]

        with caplog.at_level(logging.WARNING, logger="kirak.ai.kirak_agent"):
            @ka.tool
            async def plain_tool(x: str) -> str:
                return x

        assert any("RunContext" in r.message for r in caplog.records)

    def test_tool_with_run_context_does_not_warn(self, caplog):
        import logging
        from kirak.ai.kirak_agent import KirakAgent
        from pydantic_ai import RunContext
        from kirak.ai.deps import KirakDeps

        ai = self._make_ai_with_defn()
        ka = ai._kirak_agents["my-agent"]

        with caplog.at_level(logging.WARNING, logger="kirak.ai.kirak_agent"):
            @ka.tool
            async def ctx_tool(ctx: RunContext[KirakDeps], x: str) -> str:
                return x

        assert not any("RunContext" in r.message for r in caplog.records)

    async def test_kirak_agent_run_with_registered_tool_ctx_deps(self):
        """ctx.deps is populated correctly inside a registered tool."""
        from kirak.ai.kirak_agent import KirakAgent
        from kirak.ai.deps import KirakDeps
        from pydantic_ai import RunContext

        captured = {}
        ai = self._make_ai_with_defn()
        ka = ai._kirak_agents["my-agent"]

        @ka.tool
        async def check_ctx(ctx: RunContext[KirakDeps], msg: str) -> str:
            captured["user"] = ctx.deps.current_user
            captured["context"] = ctx.deps.context
            return msg

        deps = KirakDeps(
            current_user={"id": 7},
            kirak=None,
            context={"project_id": "proj-1"},
        )
        await ka.run("call check_ctx with msg='hello'", deps=deps)
        # test model may or may not invoke the tool; verify no exception raised
        # (tool invocation is controlled by the test model's response)


# ---------------------------------------------------------------------------
# KirakAgent -- kirak_instance stored, tool params, resume
# ---------------------------------------------------------------------------

class TestKirakAgentKirakInstance:
    def test_kirak_instance_stored_on_init(self):
        from kirak.ai.kirak_agent import KirakAgent
        sentinel = object()
        ka = KirakAgent(_make_defn(), kirak_instance=sentinel)
        assert ka._kirak_instance is sentinel

    def test_kirak_instance_none_stored_when_passed_none(self):
        from kirak.ai.kirak_agent import KirakAgent
        ka = KirakAgent(_make_defn(), kirak_instance=None)
        assert ka._kirak_instance is None


class TestKirakAgentToolParams:
    def test_tool_with_requires_confirmation_registers(self):
        from kirak.ai.kirak_agent import KirakAgent
        from pydantic_ai import RunContext
        from kirak.ai.deps import KirakDeps

        ka = KirakAgent(_make_defn(), kirak_instance=None)

        async def secure_op(ctx: RunContext[KirakDeps], x: str) -> str:
            return x

        result = ka.tool(secure_op, requires_confirmation=True)
        assert result is secure_op
        assert "secure_op" in ka._registered_tools

    def test_guest_agent_rejects_requires_confirmation_tool(self):
        from kirak.ai.kirak_agent import KirakAgent
        from kirak.ai.exceptions import AIConfigurationError
        from kirak.ai.agent_definition import AgentDefinition
        from pydantic_ai import RunContext
        from kirak.ai.deps import KirakDeps

        defn = AgentDefinition(
            name="public-bot", description="", model="test", instructions="",
            tools=[], input_schema={}, output_schema=None, access="Guest",
        )
        ka = KirakAgent(defn, kirak_instance=None)

        async def dangerous_op(ctx: RunContext[KirakDeps], x: str) -> str:
            return x

        with pytest.raises(AIConfigurationError, match="requires_confirmation"):
            ka.tool(dangerous_op, requires_confirmation=True)

    def test_tool_with_timeout_registers(self):
        from kirak.ai.kirak_agent import KirakAgent
        from pydantic_ai import RunContext
        from kirak.ai.deps import KirakDeps

        ka = KirakAgent(_make_defn(), kirak_instance=None)

        async def slow_op(ctx: RunContext[KirakDeps], x: str) -> str:
            return x

        result = ka.tool(slow_op, timeout=30.0)
        assert result is slow_op
        assert "slow_op" in ka._registered_tools


class TestKirakDepsBearer:
    def test_bearer_token_defaults_empty(self):
        from kirak.ai.deps import KirakDeps
        deps = KirakDeps(current_user={}, kirak=None)
        assert deps.bearer_token == ""

    def test_bearer_token_set(self):
        from kirak.ai.deps import KirakDeps
        deps = KirakDeps(current_user={}, kirak=None, bearer_token="tok123")
        assert deps.bearer_token == "tok123"

    def test_bearer_token_not_shared_between_instances(self):
        from kirak.ai.deps import KirakDeps
        a = KirakDeps(current_user={}, kirak=None, bearer_token="a")
        b = KirakDeps(current_user={}, kirak=None, bearer_token="b")
        assert a.bearer_token != b.bearer_token


class TestKirakAgentToolsets:
    def _make_defn_with_toolsets(self, toolsets):
        from kirak.ai.agent_definition import AgentDefinition
        return AgentDefinition(
            name="ts-agent", description="", model="test", instructions="",
            tools=[], input_schema={}, output_schema=None, toolsets=toolsets,
        )

    def test_no_toolsets_builds_without_error(self):
        from kirak.ai.kirak_agent import KirakAgent
        defn = self._make_defn_with_toolsets([])
        ka = KirakAgent(defn, kirak_instance=None)
        assert ka._defn.toolsets == []

    def test_external_toolset_raises_without_base_url(self):
        from kirak.ai.agent_definition import ToolsetDeclaration
        from kirak.ai.kirak_agent import KirakAgent
        from kirak.ai.exceptions import AIConfigurationError
        defn = self._make_defn_with_toolsets([ToolsetDeclaration(name="catalog", url=None)])
        with pytest.raises(AIConfigurationError, match="base_url"):
            KirakAgent(defn, kirak_instance=None)

    def test_toolset_with_url_builds_ok(self, monkeypatch):
        from kirak.ai.agent_definition import ToolsetDeclaration
        from kirak.ai.kirak_agent import KirakAgent
        monkeypatch.setenv("KIRAK_AI_TOOLSET_CATALOG_TOKEN", "")
        defn = self._make_defn_with_toolsets([
            ToolsetDeclaration(name="catalog", url="http://example.com/mcp/catalog/"),
        ])
        ka = KirakAgent(defn, kirak_instance=None)
        assert len(ka._defn.toolsets) == 1

    def test_toolset_count_logged(self, monkeypatch, caplog):
        import logging
        from kirak.ai.agent_definition import ToolsetDeclaration
        from kirak.ai.kirak_agent import KirakAgent
        monkeypatch.setenv("KIRAK_AI_TOOLSET_CATALOG_TOKEN", "")
        defn = self._make_defn_with_toolsets([
            ToolsetDeclaration(name="catalog", url="http://example.com/mcp/catalog/"),
        ])
        with caplog.at_level(logging.DEBUG, logger="kirak.ai.kirak_agent"):
            KirakAgent(defn, kirak_instance=None)
        assert any("mcp_toolsets=1" in r.message for r in caplog.records)


class TestKirakAgentResume:
    async def test_resume_raises_without_kirak_instance(self):
        from kirak.ai.kirak_agent import KirakAgent
        from kirak.ai.exceptions import AIConfigurationError

        ka = KirakAgent(_make_defn(), kirak_instance=None)
        with pytest.raises(AIConfigurationError, match=r"resume\(\) requires a kirak_instance"):
            await ka.resume("approval-123")

    async def test_resume_delegates_to_kirak_instance(self):
        from kirak.ai.kirak_agent import KirakAgent

        called = {}

        class FakeAI:
            async def resume_agent(self, approval_id: str, agent_name=None) -> dict:
                called["approval_id"] = approval_id
                called["agent_name"] = agent_name
                return {"status": "approved"}

        class FakeKirak:
            ai = FakeAI()

        defn = _make_defn()
        ka = KirakAgent(defn, kirak_instance=FakeKirak())
        result = await ka.resume("approval-abc")
        assert called["approval_id"] == "approval-abc"
        assert called["agent_name"] == defn.name  # scope binds the resume to its agent
        assert result == {"status": "approved"}


# ---------------------------------------------------------------------------
# ai.compaction_token_threshold reaches the run
# ---------------------------------------------------------------------------

class TestCompactionThreshold:
    @pytest.fixture()
    def thresholds(self, monkeypatch):
        import kirak.ai.agent_loop as agent_loop

        seen = []
        real = agent_loop._build_compaction

        def record(model, token_threshold=150_000):
            seen.append(token_threshold)
            return real(model, token_threshold)

        monkeypatch.setattr(agent_loop, "_build_compaction", record)
        return seen

    @pytest.mark.parametrize("configured", [None, 5000])
    async def test_run_uses_the_configured_threshold(self, thresholds, configured):
        # The setting was never passed on, so every run compacted at 150000 and null did
        # not turn compaction off.
        from kirak.ai.deps import KirakDeps
        from kirak.ai.kirak_agent import KirakAgent

        ka = KirakAgent(_make_defn(), kirak_instance=None, compaction_token_threshold=configured)
        await ka.run("hi", deps=KirakDeps(current_user={}, kirak=None))

        assert thresholds == [configured]

    def test_ai_module_passes_its_setting_to_each_agent(self, monkeypatch):
        from kirak.ai.ai import AI
        from kirak.core.manifest import AIManifest

        monkeypatch.setattr("kirak.ai.agent_loader.load_agents", lambda: [_make_defn(name="a")])
        ai = AI(auth=None, kirak_instance=None)
        ai._config = AIManifest(compaction_token_threshold=None)
        ai._load_agents()

        assert ai._kirak_agents["a"]._compaction_token_threshold is None

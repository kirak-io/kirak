# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""KirakAgent -- persistent pydantic-ai Agent wrapper built once from an AgentDefinition."""

import inspect
import logging
import time
from typing import Any, Mapping, Optional

from pydantic_ai import Agent, RunContext

from .agent_definition import AgentDefinition, check_tool_options
from .retrying_model import RetryingModel, with_retries
from .agent_loop import DEFAULT_COMPACTION_TOKEN_THRESHOLD
from .deps import KirakDeps

ANTHROPIC_PREFIX = "anthropic:"


# With a fallback, the model is retried once before it: each request of an outage would wait the
# full retries (about 40 s) first, and an agent run makes many.
FALLBACK_RETRY_DELAYS_S = (2,)


def _agent_model(defn: AgentDefinition):
    """The agent's model, retried on transient errors; with fallback_model, a request that still
    fails after one retry (or fails with any other provider error, such as a quota) goes to the
    fallback, retried in full. A Gemini outage outlasted the retries for hours and stopped every
    build of an agent on it."""
    if not defn.fallback_model:
        return with_retries(defn.model)
    from pydantic_ai.models.fallback import FallbackModel
    return FallbackModel(RetryingModel(defn.model, FALLBACK_RETRY_DELAYS_S), with_retries(defn.fallback_model))


_log = logging.getLogger(__name__)


class KirakAgent:
    """
    Wraps a persistent pydantic_ai.Agent built once from an AgentDefinition.

    Native tools (from JSON 'tools' list) are registered at construction.
    Application tools are registered later via @kirak.agent("name").tool,
    which calls self._agent.tool() on the already-constructed Agent instance.
    """

    def __init__(self, defn: AgentDefinition, kirak_instance,
                 models: Optional[Mapping[str, Any]] = None,
                 compaction_token_threshold: Optional[int] = DEFAULT_COMPACTION_TOKEN_THRESHOLD,
                 request_timeout_seconds: Optional[int] = None) -> None:
        _t0 = time.monotonic()
        self._name = defn.name
        self._defn = defn
        self._compaction_token_threshold = compaction_token_threshold  # None: no compaction
        self._registered_tools: set = set()  # duplicate guard -- see risk note in redesign doc
        self._run_ending_tools: list = []  # tool(ends_run=True): (fn, retries), see output_types()
        self._kirak_instance = kirak_instance

        from kirak.core.runtime import build_at_import
        # Built at import (a Worker's snapshot), the model resolves on the first run: resolving it
        # imports the provider's SDK, and jiter (anthropic, openai) asks for random bytes when it
        # loads, which a Worker refuses before its first request.
        agent_kwargs: dict = {"model": _agent_model(defn), "deps_type": KirakDeps,
                              "defer_model_check": build_at_import()}
        if defn.output_schema:
            agent_kwargs["output_type"] = defn.output_schema
        # Per-request timeout bounds each provider call (not the whole run); a hung
        # provider fails fast while slow tools and multi-turn runs are unaffected.
        model_settings: dict = {}
        if request_timeout_seconds is not None:
            model_settings["timeout"] = request_timeout_seconds
        if defn.temperature is not None:
            model_settings["temperature"] = defn.temperature
        if defn.thinking is not None:
            model_settings["thinking"] = defn.thinking
        if str(defn.model).startswith(ANTHROPIC_PREFIX):
            # Anthropic caches only when asked; without it every request of a run paid full
            # price for the instructions, tools and history it had just sent. The
            # breakpoint moves forward with the conversation.
            model_settings["anthropic_cache"] = True
        if model_settings:
            agent_kwargs["model_settings"] = model_settings

        from pydantic_ai.tools import Tool as PydanticTool
        from kirak.core.tool_declarations import needs_confirmation
        from .native_tools import make_native_tool

        _models: Mapping[str, Any] = models or {}
        native_tools = []
        for tool_ref in defn.tools:
            requires_approval = needs_confirmation(tool_ref, _models)
            if requires_approval and defn.access == "Guest":
                from .exceptions import AIConfigurationError
                raise AIConfigurationError(
                    f"Agent '{defn.name}': access 'Guest' is incompatible with requires_confirmation "
                    f"(tool: {tool_ref.name}, which writes or deletes). Approvals require an authenticated "
                    "caller; set access to 'User' or higher, or set requires_confirmation: false on the tool."
                )
            fn, schema = make_native_tool(tool_ref, _models)
            if fn.__name__ not in self._registered_tools:
                schema_tool = PydanticTool.from_schema(
                    fn,
                    name=fn.__name__,
                    description=fn.__doc__ or fn.__name__,
                    json_schema=schema,
                    takes_ctx=True,
                )
                tool = PydanticTool(
                    fn, takes_ctx=True, name=fn.__name__,
                    requires_approval=requires_approval,
                    timeout=tool_ref.timeout,
                    function_schema=schema_tool.function_schema,
                )
                native_tools.append(tool)
                self._registered_tools.add(fn.__name__)
        self._native_tools: list = native_tools  # PydanticTool objects; kept for inspection
        if native_tools:
            agent_kwargs["tools"] = native_tools

        if defn.toolsets:
            from .mcp_toolsets import KirakMCPToolset, resolve_static_token
            mcp_toolsets = []
            for ts in defn.toolsets:
                if ts.url is not None:
                    token = resolve_static_token(ts.name)
                    mcp_toolsets.append(KirakMCPToolset(ts.name, ts.url, static_token=token))
                else:
                    url = _resolve_toolset_url(ts.name, kirak_instance)
                    mcp_toolsets.append(KirakMCPToolset(ts.name, url, static_token=None))
            agent_kwargs["toolsets"] = mcp_toolsets

        self._agent: Agent = Agent(**agent_kwargs)

        if defn.instructions:
            static = defn.instructions

            @self._agent.system_prompt
            def _static(ctx: RunContext[KirakDeps]) -> str:  # noqa: F841
                return static

        @self._agent.system_prompt
        def _dynamic(ctx: RunContext[KirakDeps]) -> str:  # noqa: F841
            return ctx.deps.extra_context

        native_count = len(self._registered_tools)
        toolset_count = len(defn.toolsets)
        elapsed_ms = int((time.monotonic() - _t0) * 1000)
        _log.debug(
            "KirakAgent constructed: name=%s model=%s native_tools=%d mcp_toolsets=%d elapsed_ms=%d",
            defn.name, defn.model, native_count, toolset_count, elapsed_ms,
        )

    @property
    def defn(self) -> AgentDefinition:
        return self._defn

    def tool(self, fn, requires_confirmation: bool = False, timeout: float | None = None,
             ends_run: bool = False, retries: int | None = None):
        """Register an application-level Python tool on this agent.

        Tools with 'ctx: RunContext[KirakDeps]' as their first parameter are
        registered via agent.tool() and receive full per-request context.
        Tools without RunContext are registered via agent.tool_plain() and
        produce a warning -- they must use ContextVars for per-request state.

        ends_run=True makes a call to the tool the end of the run: its return
        value is the run's output and the model gets no further request (for a
        tool that hands the turn to the user, such as asking a question). Raise
        pydantic_ai.ModelRetry from it to have the model correct its call. It
        cannot need confirmation, and timeout does not apply to it.

        retries is how many times the model may correct a call after ModelRetry
        (or invalid arguments); unset, pydantic-ai's default (1) applies.

        Usage:
            @kirak.agent("my-agent").tool
            async def my_tool(ctx: RunContext[KirakDeps], arg: str) -> str:
                ...
        """
        check_tool_options(self._defn, fn, requires_confirmation, ends_run)
        if ends_run:
            return self._add_run_ending_tool(fn, retries)
        name = getattr(fn, "__name__", None)
        if name and name in self._registered_tools:
            return fn
        if _has_run_context_first_param(fn):
            self._agent.tool(fn, requires_approval=requires_confirmation, timeout=timeout, retries=retries)
        else:
            _warn_if_missing_run_context(fn)
            self._agent.tool_plain(fn, requires_approval=requires_confirmation, timeout=timeout,
                                   retries=retries)
        if name:
            self._registered_tools.add(name)
        _log.debug("KirakAgent tool registered: agent=%s tool=%s", self._name, name)
        return fn

    def _add_run_ending_tool(self, fn, retries: int | None):
        """Keep fn as an output function: pydantic-ai ends the run when the model calls it."""
        name = fn.__name__
        if name in self._registered_tools:
            return fn
        self._run_ending_tools.append((fn, retries))
        self._registered_tools.add(name)
        _log.debug("KirakAgent run-ending tool registered: agent=%s tool=%s", self._name, name)
        return fn

    def output_types(self, *base) -> list:
        """The run's output types: base (for example str) plus one output tool per run-ending tool."""
        from pydantic_ai import ToolOutput
        return [*base, *(ToolOutput(fn, name=fn.__name__, max_retries=retries)
                         for fn, retries in self._run_ending_tools)]

    async def run(
        self,
        prompt: str,
        deps: KirakDeps,
        *,
        message_history=None,
        deferred_tool_results=None,
        extra_capabilities=None,
        max_budget_usd: Optional[float] = None,
        usage=None,
        record=None,
        attachments=None,
    ):
        """Run the agent and return (pydantic-ai RunResult, trace_events list).

        extra_capabilities is merged into the capabilities list after hooks and
        compaction -- used by the dispatch layer to inject HandleDeferredToolCalls
        per-call without mutating the persistent Agent. record (agent_loop.RunRecord)
        receives the trace and each response's usage, so the caller keeps them if the
        run raises.

        usage is a pydantic-ai RunUsage every goal_condition iteration adds to, so
        max_turns and max_budget_usd cap all iterations together.
        """
        from .agent_loop import build_capabilities, build_usage_limits, _run_with_goal

        tool_count = len(list(self._agent._function_toolset.tools))
        capabilities, trace_events = build_capabilities(self._defn.model, tool_count,
                                                        self._compaction_token_threshold, record,
                                                        self._defn.fallback_model)
        if extra_capabilities:
            capabilities.extend(extra_capabilities)
        output_kwargs = {}
        if self._run_ending_tools:
            # require_tool_use: a run-ending tool is the only way to finish, so the model is
            # made to call one (asked again on a text answer) instead of the run failing with
            # TOOL_NOT_USED after it. Gemma answered in text on 1 run in 4 of a Studio review.
            text = () if self._defn.require_tool_use else (self._defn.output_schema or str,)
            output_kwargs["output_type"] = self.output_types(*text)

        result = await _run_with_goal(
            self._agent,
            prompt,
            {
                "goal_condition": self._defn.goal_condition,
                "max_iterations": self._defn.max_iterations,
                "reviewer_model": self._defn.reviewer_model,
            },
            build_usage_limits(self._defn.max_turns, max_budget_usd),
            message_history=message_history,
            deferred_tool_results=deferred_tool_results,
            attachments=attachments,
            deps=deps,
            capabilities=capabilities,
            usage=usage,
            **output_kwargs,
        )
        return result, trace_events

    async def resume(self, approval_id: str) -> dict:
        """Resume a paused agent run after a deferred tool call is approved or rejected."""
        if self._kirak_instance is None:
            from .exceptions import AIConfigurationError
            raise AIConfigurationError("resume() requires a kirak_instance")
        return await self._kirak_instance.ai.resume_agent(approval_id, agent_name=self._defn.name)


def _resolve_toolset_url(server_name: str, kirak_instance) -> str:
    """Derive the URL for a Kirak-own MCP server from manifest.base_url and the MCP prefix."""
    from .exceptions import AIConfigurationError
    from kirak.catalog.specs.mcp import path_prefix
    try:
        base_url = (kirak_instance.manifest.base_url or "").rstrip("/") if kirak_instance else ""
    except AttributeError:
        base_url = ""
    if not base_url:
        raise AIConfigurationError(
            f"Toolset '{server_name}' is a Kirak-own server but 'base_url' is not set in kirak.json. "
            "Set base_url to the app's public URL (e.g. \"https://api.example.com\")."
        )
    routes = getattr(kirak_instance.manifest, "routes", None)
    return f"{base_url}{path_prefix(getattr(routes, 'module_prefixes', None) or {})}/{server_name}/"


def _has_run_context_first_param(fn) -> bool:
    """Return True if fn's first parameter is annotated with RunContext[...]."""
    try:
        sig = inspect.signature(fn)
        params = list(sig.parameters.values())
        if not params:
            return False
        ann = params[0].annotation
        if ann is inspect.Parameter.empty:
            return False
        return "RunContext" in str(ann)
    except (TypeError, ValueError):
        return False


def _warn_if_missing_run_context(fn) -> None:
    """Warn when an application tool does not accept RunContext[KirakDeps] as first param.

    Tools without RunContext cannot access ctx.deps (current_user, kirak instance,
    extra_context, context dict). They still work but must use ContextVars for
    per-request state -- which is the pattern the redesign is eliminating.
    """
    try:
        sig = inspect.signature(fn)
        params = list(sig.parameters.values())
        if not params:
            return
        first = params[0]
        ann = first.annotation
        if ann is inspect.Parameter.empty:
            _log.warning(
                "Tool '%s' has no type annotation on its first parameter. "
                "Add 'ctx: RunContext[KirakDeps]' to access per-request context.",
                getattr(fn, "__name__", fn),
            )
            return
        # Accept if the annotation mentions RunContext (handles string annotations too).
        ann_str = str(ann)
        if "RunContext" not in ann_str:
            _log.warning(
                "Tool '%s' first parameter is not RunContext[KirakDeps] (got %s). "
                "It cannot access ctx.deps. Consider migrating to RunContext.",
                getattr(fn, "__name__", fn), ann_str,
            )
    except (TypeError, ValueError):
        pass

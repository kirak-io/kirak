# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""AI module - thin wrapper around pydantic-ai with Kirak envelope."""

from typing import Any, Dict, List, Optional

from ..core.base_module import BaseModule
from ..core.error_response import create_success_response
from ..core.exceptions import KirakException


class AI(BaseModule):
    """AI module: agent and prompt orchestration. Embeddings live in the vector module (kirak.vector)."""

    def __init__(self, db_pool=None, models=None, auth=None, slug: str = "ai", kirak_instance=None):
        super().__init__(db_pool=db_pool, models=models, auth=auth, slug=slug)
        self._config = None
        self._kirak_instance = kirak_instance

    def _setup_module(self):
        self.model_name = "ai"
        self.slug = "ai"
        self._default_model = "ai"
        self._kirak_agents: dict = {}  # name -> KirakAgent, built on first use
        self._pending_tools: dict = {}  # name -> [(fn, kwargs)] added before the agent was built
        self._agent_definitions: Optional[dict] = None  # name -> AgentDefinition, read once
        self.operations = {
            "_run_agent": _run_agent,
            "_prompt": _prompt,
        }

    def agent_definitions(self) -> dict:
        """The agents/*.json files, read and checked once (no pydantic-ai: an agent's routes
        need only its definition)."""
        if self._agent_definitions is None:
            from .agent_loader import load_agents
            self._agent_definitions = {defn.name: defn for defn in load_agents()}
        return self._agent_definitions

    def ensure_agent(self, name: str):
        """The named KirakAgent, built on its first use. None when no agent file has that name.
        An agent's model and provider key are needed only then, as for every other module."""
        ka = self._kirak_agents.get(name)
        if ka is None:
            defn = self.agent_definitions().get(name)
            if defn is None:
                return None
            ka = self._build_agent(defn)
            self._kirak_agents[name] = ka
            for fn, kwargs in self._pending_tools.pop(name, []):
                ka.tool(fn, **kwargs)
        return ka

    def add_tool(self, name: str, fn, **kwargs) -> None:
        """Register a tool on the named agent. Kept until the agent is built, so registering
        tools at startup does not build the agent (and does not need its provider key)."""
        ka = self._kirak_agents.get(name)
        if ka is not None:
            ka.tool(fn, **kwargs)
            return
        defn = self.agent_definitions().get(name)
        if defn is None:
            raise ValueError(f"No agent '{name}' registered")
        from .agent_definition import check_tool_options
        check_tool_options(defn, fn, kwargs.get("requires_confirmation", False), kwargs.get("ends_run", False))
        self._pending_tools.setdefault(name, []).append((fn, kwargs))

    def _load_agents(self) -> None:
        """Build every agent now (tests and tooling; the server builds each on first use)."""
        from .model_prices import install
        install(self.config.model_prices)
        for defn in self.agent_definitions().values():
            self.ensure_agent(defn.name)

    def _build_agent(self, defn):
        from .kirak_agent import KirakAgent
        from .model_prices import install
        install(self.config.model_prices)
        models = getattr(self._kirak_instance, "models", None) or {}
        return KirakAgent(
            defn, self._kirak_instance,
            models=models,
            compaction_token_threshold=self.config.compaction_token_threshold,
            request_timeout_seconds=self.config.request_timeout_seconds,
        )

    def validate_startup(self) -> None:
        """Load agents at startup so an invalid agents/*.json stops the app with a
        message naming the file, as the docs promise. Runs outside the router-mount
        error handling; otherwise one bad file drops the whole AI router with only a
        warning and every /ai route 404s. Built at import (a Worker's snapshot), the
        files are checked and the agents are built on first use: pydantic-ai does not fit in
        the snapshot."""
        from .agent_loader import validate_model_keys
        validate_model_keys(self.agent_definitions().values(), self.config.default_model)

    async def purge_account(self, user_id: Any) -> None:
        from kirak.core.context import as_system
        with as_system():
            await self._kirak_instance.destroy("ai_conversations", {"user_id": user_id})
            await self._kirak_instance.destroy("ai_approvals", {"user_id": user_id})

    @property
    def config(self):
        if self._config is None:
            from kirak.core.manifest import AIManifest
            self._config = (
                self._kirak_instance.manifest.ai
                if self._kirak_instance and hasattr(self._kirak_instance, "manifest")
                else AIManifest()
            )
        return self._config

    def _get_model(self, params: Dict[str, Any]) -> Optional[str]:
        """Return pydantic-ai model string. params["model"] takes precedence over config."""
        return params.get("model") or self.config.default_model or None

    def agent(self, name: str):
        """Return the KirakAgent for the named agent.

        Usage: @kirak.agent("billing-agent").tool  -- register tools
               await kirak.ai.agent("billing-agent").run(prompt, deps)  -- run
        """
        ka = self.ensure_agent(name)
        if ka is not None:
            return ka
        raise KirakException(f"No agent: '{name}'", code="AGENT_NOT_FOUND", status_code=404)

    async def prompt(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Simple one-shot LLM call. No tools, no history, no agent definition required."""
        if not params:
            raise KirakException("Prompt parameters are required", code="MISSING_PARAMS", status_code=400)
        if "prompt" not in params:
            raise KirakException("prompt is required", code="MISSING_PROMPT", status_code=400)
        return await self.dispatch(self.model_name, "prompt", params)

    async def run_agent(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if not params:
            raise KirakException("Agent parameters are required", code="MISSING_PARAMS", status_code=400)
        if "prompt" not in params and "message" not in params and "agent" not in params:
            raise KirakException("prompt or message is required", code="MISSING_PROMPT", status_code=400)
        return await self.dispatch(self.model_name, "run_agent", params)

    async def resume_agent(self, approval_id: str, agent_name: Optional[str] = None,
                           approved: bool = True, decisions: Optional[Dict[str, bool]] = None) -> Dict[str, Any]:
        """Resume an agent run that was paused waiting for tool-call approval.

        Authorizes the ambient caller against the approval's owner (a system caller
        bypasses), atomically claims it, builds DeferredToolResults, and re-runs the
        agent with the original params plus the deferred tool results. agent_name, when
        given by the calling scope, is checked against the one the approval was created
        for. approved=False declines: the approval is used up and the run ends
        ({"status": "cancelled"}), as POST /ai/agents/{name}/resume does. decisions decides
        each waiting tool call by its tool_call_id (pending_approval lists them): a declined call
        is reported to the model as denied; when every call is declined the run is cancelled.
        """
        from .agent_loop import consume_approval
        from kirak.core.context import get_user_context

        state = await consume_approval(
            await _redis_or_none(), approval_id, caller=get_user_context(), agent_name=agent_name,
            kirak=self._kirak_instance)
        waiting = [call["tool_call_id"] for call in state.get("pending_approvals", [])]
        if decisions is not None:
            approvals = {call_id: bool(decisions.get(call_id, False)) for call_id in waiting}
        else:
            approvals = {call_id: approved for call_id in waiting}
        if not any(approvals.values()):
            return create_success_response(data={"status": "cancelled"})

        from pydantic_ai.messages import ModelMessagesTypeAdapter
        from pydantic_ai.capabilities.deferred_tool_handler import DeferredToolResults

        history = ModelMessagesTypeAdapter.validate_json(state["message_history"])
        dtr = DeferredToolResults(approvals=approvals)

        resumed_params = {
            **state["original_params"],
            "prompt": state["prompt"],
            "_deferred_tool_results": dtr,
            "_deferred_message_history": history,
        }
        return await self.dispatch(self.model_name, "run_agent", resumed_params)

    async def pending_approval(self, approval_id: str, agent_name: Optional[str] = None) -> List[Dict[str, Any]]:
        """The tool calls a paused run waits on ({"tool_call_id", "tool_name", "args"} each), for
        the ambient caller who owns it; nothing is claimed. Raises APPROVAL_NOT_FOUND or FORBIDDEN."""
        from .agent_loop import read_approval
        from kirak.core.context import get_user_context

        state = await read_approval(
            await _redis_or_none(), approval_id, caller=get_user_context(), agent_name=agent_name,
            kirak=self._kirak_instance)
        return [{"tool_call_id": call.get("tool_call_id"), "tool_name": call.get("tool_name"), "args": call.get("args")}
                for call in state.get("pending_approvals", [])]

    def router(self):
        from .router import get_router
        return get_router(self)


# Keys the run protocol reads from params. Everything else is application data
# forwarded to KirakDeps.context so the agent's tools can read it via ctx.deps.context.
_OWN_KEYS = frozenset({
    "agent", "prompt", "message", "stream", "attachments",
    "conversation_id", "new_conversation",
    "instructions", "extra_context",
    "context", "max_budget_usd",
    "_bearer_token", "_client_ip", "_deferred_tool_results", "_deferred_message_history",
    "_conversation_id", "_conversation_new",
    "deps",
})
# Which conversation a run continues; a resumed run gets the resolved one (_conversation_*).
_CONVERSATION_KEYS = frozenset({"conversation_id", "new_conversation", "_conversation_id", "_conversation_new"})


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _redis_or_none():
    """The Redis client, or None when Redis is not configured or not reachable."""
    try:
        from kirak.core.utils.redis_client import get_redis_client
        return await get_redis_client()
    except Exception:
        return None


def _json_schema_to_model(schema: dict):
    """Convert a simple JSON Schema dict to a dynamic Pydantic model."""
    from typing import Any as TypingAny, Optional, Literal
    from pydantic import create_model, Field

    _TYPE_MAP = {
        "string": str,
        "integer": int,
        "number": float,
        "boolean": bool,
        "array": list,
        "object": dict,
    }
    properties = schema.get("properties", {})
    required = set(schema.get("required", []))
    field_defs: Dict[str, Any] = {}
    for name, field_schema in properties.items():
        enum_values = field_schema.get("enum")
        if enum_values is not None:
            py_type = Literal[tuple(enum_values)]
        else:
            py_type = _TYPE_MAP.get(field_schema.get("type", "string"), TypingAny)
        description = field_schema.get("description")
        if name in required:
            field_defs[name] = (py_type, Field(..., description=description) if description else ...)
        else:
            field_defs[name] = (Optional[py_type], Field(None, description=description) if description else None)
    return create_model("DynamicOutputSchema", **field_defs)


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------

async def _run_agent(ai: AI, model_name: str, params: Dict[str, Any], current_user: Any) -> Dict[str, Any]:
    """Dispatch operation for ai.run_agent(). Routes through KirakAgent."""
    import time
    from uuid import uuid4

    from pydantic_ai import ModelRetry, UnexpectedModelBehavior, UsageLimitExceeded, UserError
    from pydantic_ai.capabilities.deferred_tool_handler import HandleDeferredToolCalls
    from pydantic_ai.exceptions import ModelAPIError
    from pydantic_ai.usage import RunUsage
    from .agent_loop import (
        _ApprovalRequested,
        RunRecord,
        build_usage_dict,
        build_trace,
        model_used,
        _review_quality,
    )
    from .deps import KirakDeps
    from .provider import install_hint_for_import_error, to_kirak_error
    from .attachments import load_attachments
    from .sessions import CONVERSATION_TTL_SECONDS, open_conversation
    from kirak.core.context import user_context

    if "prompt" not in params and "message" in params:
        params = {**params, "prompt": params["message"]}

    agent_name = params.get("agent") if isinstance(params.get("agent"), str) else None
    prompt = params.get("prompt")
    if not prompt:
        raise KirakException("prompt is required", code="MISSING_PROMPT", status_code=400)

    if not agent_name:
        raise KirakException(
            "agent name is required. Use /agents/{name}/run for named agents.",
            code="MISSING_AGENT", status_code=400,
        )

    ka = ai.ensure_agent(agent_name)
    if ka is None:
        raise KirakException(f"No agent: '{agent_name}'", code="AGENT_NOT_FOUND", status_code=404)

    defn = ka.defn

    deps = params.get("deps")
    if not isinstance(deps, KirakDeps):
        extra = {k: v for k, v in params.items() if k not in _OWN_KEYS}
        deps = KirakDeps(
            current_user=current_user or {},
            kirak=ai._kirak_instance,
            extra_context=params.get("instructions", "") or params.get("extra_context", ""),
            context={**extra, **(params.get("context") or {})},
            bearer_token=params.get("_bearer_token", ""),
            client_ip=params.get("_client_ip", ""),
        )

    max_budget_usd = run_budget(defn, params)
    # A resumed run's history already holds the files it started with.
    attachments = [] if params.get("_deferred_tool_results") is not None else \
        await load_attachments(ai, params.get("attachments"), defn.model, current_user)

    _run_id = str(uuid4())
    _start = time.monotonic()

    _redis = None
    try:
        from kirak.core.utils.redis_client import get_redis_client
        _redis = await get_redis_client()
    except Exception:
        pass

    conversation_id, _conv_store, conv_history = await open_conversation(
        ai, defn.conversation, params, current_user, redis=_redis)
    _conversation_new = conversation_id is not None and conv_history is None

    dtr = params.get("_deferred_tool_results")
    restored_history = params.get("_deferred_message_history")
    effective_history = restored_history if restored_history is not None else conv_history

    async def _deferred_handler(ctx, requests):
        approval_id = await pause_run(ai, params, agent_name, prompt, current_user, conversation_id,
                                      _conversation_new, ctx.messages, requests.approvals, _redis)
        raise _ApprovalRequested(approval_id)

    result = None
    # Created here, not in ka.run, so a run that raises still has its trace and the usage of
    # the requests that completed (a cost or request cap is hit after spending).
    record = RunRecord()
    trace_events: List = record.trace_events
    _err_response = None
    run_usage = RunUsage()
    try:
        # Tools run as the caller: their Kirak calls must not inherit another identity.
        with user_context(current_user or {}):
            result, trace_events = await ka.run(
                prompt,
                deps,
                message_history=effective_history,
                deferred_tool_results=dtr,
                extra_capabilities=[HandleDeferredToolCalls(handler=_deferred_handler)],
                max_budget_usd=max_budget_usd,
                usage=run_usage,
                record=record,
                attachments=attachments,
            )
    except _ApprovalRequested as e:
        _enqueue_ai_monitoring(ai, _run_id, defn.model, agent_name, conversation_id, current_user, None, [], _start, "pending_approval", None)
        return create_success_response(data={"status": "approval_required", "approval_id": e.approval_id})
    except UsageLimitExceeded as e:
        ai.logger.warning("AI usage limit exceeded: %s", e)
        _err_response = ("USAGE_LIMIT_EXCEEDED", 429, str(e))
    except UserError as e:
        ai.logger.warning("AI user error: %s", e)
        _err_response = ("USER_ERROR", 400, str(e))
    except ModelRetry as e:
        ai.logger.error("ModelRetry escaped agent loop: %s", e, exc_info=True)
        _err_response = ("MODEL_RETRY_ESCAPED", 500, str(e))
    except UnexpectedModelBehavior as e:
        ai.logger.error("Unexpected model behavior: %s", e, exc_info=True)
        _err_response = ("UNEXPECTED_MODEL_BEHAVIOR", 500, str(e))
    except ModelAPIError as e:
        # Provider HTTP error, timeout or unreachable. Mapped without returning the
        # provider's raw body (ModelHTTPError.body can echo the key).
        provider_exc = to_kirak_error(e, defn.model, ai.logger)
        _err_response = (provider_exc.code, provider_exc.status_code, provider_exc.message)
    except ImportError as e:
        hint = install_hint_for_import_error(e)
        if hint is None:
            raise
        _err_response = ("AI_CONFIGURATION_ERROR", 500, hint)
    except KirakException as e:
        # Raised by a tool (a refused sub-agent run, say): the run still spent what it recorded.
        _enqueue_ai_monitoring(ai, _run_id, model_used(defn, record), agent_name, conversation_id, current_user,
                               record.usage_dict(), trace_events, _start, "failed", e.code)
        raise
    except Exception as e:
        ai.logger.error("Error in agent run: %s", e, exc_info=True)
        _err_response = ("AGENT_ERROR", 500, str(e))

    if _err_response is not None:
        code, status_code, message = _err_response
        spent = record.usage_dict()
        _enqueue_ai_monitoring(ai, _run_id, model_used(defn, record), agent_name, conversation_id, current_user,
                               spent, trace_events, _start, "failed", code)
        # The caller sees the spend too, for budgets of its own (a chat session's total).
        raise KirakException(message, code=code, status_code=status_code, details={"usage": spent} if spent else None)

    output = result.output
    if hasattr(output, "model_dump"):
        output = output.model_dump()

    trace = build_trace(result, trace_events)

    if defn.require_tool_use and not any(e.get("type") == "tool_call" for e in trace):
        usage_dict = build_usage_dict(result.usage, record)
        _enqueue_ai_monitoring(ai, _run_id, model_used(defn, record), agent_name, conversation_id, current_user, usage_dict, trace_events, _start, "failed", "TOOL_NOT_USED")
        raise KirakException("Agent did not use any tools as required", code="TOOL_NOT_USED", status_code=400,
                             details={"usage": usage_dict})

    usage_dict = build_usage_dict(result.usage, record)
    response_data: Dict[str, Any] = {
        "output": output,
        "model": defn.model,
        "usage": usage_dict,
        "trace": trace,
    }

    if conversation_id and _conv_store is not None:
        ttl = getattr(ai.config, "conversation_ttl_seconds", CONVERSATION_TTL_SECONDS)
        try:
            await _conv_store.save(conversation_id, result.all_messages(), ttl)
        except Exception as e:
            ai.logger.warning("Failed to save conversation: %s", e)
        response_data["conversation_id"] = conversation_id

    if defn.quality_rubric and defn.reviewer_model:
        try:
            review = await _review_quality(output, defn.quality_rubric, defn.reviewer_model)
            if review.score < defn.quality_threshold:
                _enqueue_ai_monitoring(ai, _run_id, model_used(defn, record), agent_name, conversation_id, current_user, usage_dict, trace_events, _start, "failed", "QUALITY_FAILED")
                raise KirakException(
                    f"Quality score {review.score} below threshold {defn.quality_threshold}",
                    code="QUALITY_FAILED", status_code=422,
                    details={"issues": review.issues, "usage": usage_dict},
                )
            response_data["review"] = {"score": review.score}
        except KirakException:
            raise
        except Exception as e:
            ai.logger.warning("Quality review failed: %s", e)

    _enqueue_ai_monitoring(ai, _run_id, model_used(defn, record), agent_name, conversation_id, current_user, usage_dict, trace_events, _start, "completed", None)

    return create_success_response(data=response_data)


def run_budget(defn, params: Dict[str, Any]) -> Optional[float]:
    """The run's cost cap: the caller's max_budget_usd when it is at most the agent's, else the
    agent's. A caller can lower the agent file's cap, never raise it; without one in the file the
    caller's is used. 400 VALIDATION_ERROR for a value that is not a positive number or is above
    the agent's cap, before anything runs."""
    import math

    asked = params.get("max_budget_usd")
    cap = defn.max_budget_usd
    if asked is None:
        return cap
    if isinstance(asked, bool) or not isinstance(asked, (int, float)) or not math.isfinite(asked) or asked <= 0:
        raise KirakException("max_budget_usd must be a positive number", code="VALIDATION_ERROR", status_code=400)
    if cap is not None and asked > cap:
        raise KirakException(
            f"max_budget_usd {asked} is above agent '{defn.name}''s cap of {cap}; a run can only lower it",
            code="VALIDATION_ERROR", status_code=400)
    return asked


# Run keys a paused run does not keep: the resume passes them again. A bearer token is a credential
# that must not rest in the approval store; the resume brings the caller's fresh one.
_RESUME_KEYS = frozenset({"_bearer_token", "_deferred_tool_results", "_deferred_message_history"})


async def pause_run(ai, params: Dict[str, Any], agent_name: str, prompt: str, current_user: Any,
                    conversation_id: Optional[str], conversation_new: bool, messages: Any,
                    approvals: Any, redis: Any) -> str:
    """Store a run that waits for approval of `approvals` (its tool calls) and return its
    approval_id. The streamed and the non-streamed run both pause here, so a resume, streamed
    or not, continues either the same way."""
    from uuid import uuid4
    from pydantic_ai.messages import ModelMessagesTypeAdapter
    from .agent_loop import _store_approval

    original = {k: v for k, v in params.items()
                if not isinstance(v, type) and k not in _CONVERSATION_KEYS and k not in _RESUME_KEYS}
    if conversation_id:
        # The resumed run continues this conversation; a new one is not saved until then.
        original.update(_conversation_id=conversation_id, _conversation_new=conversation_new)
    user_id = (
        current_user.get("id") or current_user.get("user_id")
        if isinstance(current_user, dict)
        else getattr(current_user, "id", None)
    )
    state = {
        "user_id": user_id,
        "agent_name": agent_name,
        "original_params": original,
        "prompt": prompt,
        "message_history": ModelMessagesTypeAdapter.dump_json(messages).decode("utf-8"),
        "pending_approvals": [
            {"tool_call_id": call.tool_call_id, "tool_name": call.tool_name, "args": call.args}
            for call in approvals
        ],
    }
    approval_id = str(uuid4())
    await _store_approval(redis, approval_id, state, ai._kirak_instance)
    return approval_id


def _enqueue_ai_monitoring(
    ai, run_id, model, agent_name, conversation_id, current_user,
    usage_dict, trace, start_time, status, error_code,
):
    """Enqueue an ai_runs row (and one ai_tool_calls row per tool call in
    trace) into kirak.monitoring -- the only run history (no prompt or output
    text). No-op if monitoring
    isn't installed."""
    monitoring = getattr(ai._kirak_instance, "monitoring", None)
    if monitoring is None:
        return

    import time

    usage_dict = usage_dict or {}
    provider = model.split(":")[0] if model and ":" in model else model
    trace = trace or []
    user_id = current_user.get("id") if isinstance(current_user, dict) else getattr(current_user, "id", None)
    tool_call_count = sum(1 for e in trace if e.get("type") == "tool_call")

    monitoring.enqueue_ai_run({
        "run_id": run_id,
        "agent_name": agent_name,
        "model": model,
        "provider": provider,
        "input_tokens": usage_dict.get("input_tokens"),
        "output_tokens": usage_dict.get("output_tokens"),
        "total_tokens": usage_dict.get("total_tokens"),
        "thinking_tokens": usage_dict.get("thinking_tokens"),
        "cached_input_tokens": usage_dict.get("cached_input_tokens"),
        "cost_usd": usage_dict.get("cost_usd"),
        "thinking_cost_usd": usage_dict.get("thinking_cost_usd"),
        "duration_ms": int((time.monotonic() - start_time) * 1000),
        "turns": usage_dict.get("requests"),
        "tool_call_count": tool_call_count,
        "status": status,
        "error_code": error_code,
        "conversation_id": conversation_id,
        "user_id": user_id,
    })

    # Pair each tool_call with its outcome by call_id (agent_loop.py's hooks
    # stamp the same tool_call_id on both) -- not by array position, which
    # would misalign if two tool calls' events ever interleave.
    outcomes_by_call_id = {
        e["call_id"]: e for e in trace if e.get("type") == "tool_result" and e.get("call_id") is not None
    }
    for event in trace:
        if event.get("type") != "tool_call":
            continue
        outcome = outcomes_by_call_id.get(event.get("call_id"))
        monitoring.enqueue_ai_tool_call({
            "run_id": run_id,
            "tool_name": event.get("name"),
            "duration_ms": outcome.get("duration_ms") if outcome else None,
            "status": outcome.get("status") if outcome else None,
            "error_message": outcome.get("error") if outcome else None,
        })


# ---------------------------------------------------------------------------
# _prompt -- simple one-shot LLM call (no tools, no history, no agent definition)
# ---------------------------------------------------------------------------

async def _prompt(ai: AI, model_name: str, params: Dict[str, Any], current_user: Any) -> Dict[str, Any]:
    from pydantic_ai import Agent, UsageLimitExceeded, UserError, UnexpectedModelBehavior
    from pydantic_ai.exceptions import ModelAPIError
    from .agent_loop import build_usage_dict
    from .exceptions import AIConfigurationError
    from .provider import install_hint_for_import_error, to_kirak_error

    if "prompt" not in params and "message" in params:
        params = {**params, "prompt": params["message"]}

    instructions = params.get("instructions", "")
    prompt_text = params["prompt"]

    model = ai._get_model(params)
    if not model:
        raise KirakException(
            "model is required. Set 'model' in the request or configure 'default_model' in kirak.json -> ai.",
            code="MISSING_MODEL", status_code=400,
        )
    from .retrying_model import with_retries
    agent_kwargs: Dict[str, Any] = {"model": with_retries(model)}
    if instructions:
        agent_kwargs["system_prompt"] = instructions

    output_schema = params.get("output_schema")
    if isinstance(output_schema, dict):
        output_schema = _json_schema_to_model(output_schema)
    if output_schema:
        agent_kwargs["output_type"] = output_schema

    # Per-request timeout: bounds each provider call (not the whole run), so a hung
    # provider fails fast while slow tools and multi-turn runs are unaffected.
    settings: Dict[str, Any] = {"timeout": ai.config.request_timeout_seconds}
    if params.get("temperature") is not None:
        settings["temperature"] = params["temperature"]
    if params.get("max_tokens") is not None:
        settings["max_tokens"] = params["max_tokens"]
    agent_kwargs["model_settings"] = settings

    from .attachments import load_attachments, user_prompt
    attachments = await load_attachments(ai, params.get("attachments"), model, current_user)

    from .model_prices import install
    install(ai.config.model_prices)
    agent = Agent(**agent_kwargs)
    try:
        result = await agent.run(user_prompt(prompt_text, attachments))
    except ModelAPIError as e:
        # Provider HTTP error, timeout or unreachable. Maps to the Kirak envelope
        # without ever returning the provider's raw body (ModelHTTPError.body).
        raise to_kirak_error(e, model, ai.logger)
    except ImportError as e:
        hint = install_hint_for_import_error(e)
        if hint is None:
            raise
        raise AIConfigurationError(hint)
    except UsageLimitExceeded as e:
        ai.logger.warning("Prompt usage limit exceeded: %s", e)
        raise KirakException(str(e), code="USAGE_LIMIT_EXCEEDED", status_code=429)
    except UserError as e:
        ai.logger.warning("Prompt user error: %s", e)
        raise KirakException(str(e), code="USER_ERROR", status_code=400)
    except UnexpectedModelBehavior as e:
        ai.logger.error("Unexpected model behavior in prompt: %s", e, exc_info=True)
        raise KirakException(str(e), code="UNEXPECTED_MODEL_BEHAVIOR", status_code=500)
    except Exception as e:
        ai.logger.error("Error in prompt: %s", e, exc_info=True)
        raise KirakException(str(e), code="PROMPT_ERROR", status_code=500)

    output = result.output
    if hasattr(output, "model_dump"):
        output = output.model_dump()

    return create_success_response(data={
        "output": output,
        "model": model,
        "usage": build_usage_dict(result.usage),
    })

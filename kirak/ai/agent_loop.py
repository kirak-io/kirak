# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Agent loop helpers -- hooks, budget, trace, goal loop, quality review, approval store."""

import json
import logging
import time
import uuid
from typing import Any, Dict, List, Optional

from kirak.core.redact import redact_text
from kirak.core.utils.redis_keys import redis_key

logger = logging.getLogger("ai")

# A failed tool's error is kept for monitoring (ai_tool_calls.error_message): redacted, and
# capped so a tool that echoes its whole input cannot fill the row with it.
_TOOL_ERROR_MAX_CHARS = 300


# ---------------------------------------------------------------------------
# Internal exception: signals a requires_confirmation tool was triggered.
# Raised from HandleDeferredToolCalls handler to break out of agent.run().
# ---------------------------------------------------------------------------

class _ApprovalRequested(Exception):
    def __init__(self, approval_id: str):
        self.approval_id = approval_id
        super().__init__(f"Approval required: {approval_id}")


# Matches ai.compaction_token_threshold's default in kirak.json.
DEFAULT_COMPACTION_TOKEN_THRESHOLD = 150_000
# The sliding-window tier keeps 1/N of the threshold, leaving room for the rest to fit.
_SLIDING_WINDOW_KEEP_DIVISOR = 2

# Usage-detail keys pydantic-ai uses for a response's thinking (reasoning) tokens. Each is a
# readable part of output_tokens, billed at the output rate, not tokens on top of it.
_THINKING_DETAIL_KEYS = ("thoughts_tokens", "reasoning_tokens", "thinking_tokens")


class RunRecord:
    """What a run's hooks record while it runs: the trace and the usage of each model response.

    The caller creates it and passes it in, so a run that fails still has what it recorded up
    to the failure: its tool calls, and the tokens and cost of the requests that completed.
    """

    def __init__(self) -> None:
        self.trace_events: List[Dict[str, Any]] = []
        self.requests = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.cached_input_tokens = 0
        self.thinking_tokens = 0
        self.cost_usd: Optional[float] = None
        self.thinking_cost_usd: Optional[float] = None
        self.models: set = set()  # the names the providers report for the models that answered

    def add_response(self, response) -> None:
        usage = response.usage
        thinking = _thinking_tokens(usage)
        self.requests += 1
        if getattr(response, "model_name", None):
            self.models.add(response.model_name)
        self.input_tokens += usage.input_tokens or 0
        self.output_tokens += usage.output_tokens or 0
        self.cached_input_tokens += usage.cache_read_tokens or 0
        self.thinking_tokens += thinking
        price = _response_price(response)
        if price is None:
            return
        self.cost_usd = (self.cost_usd or 0.0) + float(price.total_price)
        if thinking and usage.output_tokens:
            share = float(price.output_price) * thinking / usage.output_tokens
            self.thinking_cost_usd = (self.thinking_cost_usd or 0.0) + share

    def usage_dict(self) -> Optional[Dict[str, Any]]:
        """The usage of the requests that completed, or None when none did."""
        if not self.requests:
            return None
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.input_tokens + self.output_tokens,
            "requests": self.requests,
            "cost_usd": self.cost_usd,
            **self.detail_dict(),
        }

    def detail_dict(self) -> Dict[str, Any]:
        """Cached input and thinking: read from each response, which a run's total usage lacks."""
        return {
            "cached_input_tokens": self.cached_input_tokens,
            "thinking_tokens": self.thinking_tokens,
            "thinking_cost_usd": self.thinking_cost_usd,
        }


def model_used(defn: Any, record: Optional[RunRecord]) -> str:
    """The model monitoring records for a run: the agent's fallback_model when only it answered
    (the agent's model failed on every request), else the agent's model."""
    fallback = getattr(defn, "fallback_model", None)
    if not fallback or record is None or not record.models:
        return defn.model
    primary = str(defn.model).split(":", 1)[-1]
    return defn.model if primary in record.models else fallback


def _thinking_tokens(usage) -> int:
    details = getattr(usage, "details", None) or {}
    return max((details.get(key) or 0 for key in _THINKING_DETAIL_KEYS), default=0)


def _response_price(response):
    """The response's price from genai-prices, or None when the model has no pricing data."""
    try:
        return response.cost()
    except Exception:
        # No model name, or a model genai-prices does not know: cost is unknown, as for the run.
        return None


def _build_kirak_hooks(model: str, record: Optional[RunRecord] = None):
    """Build a pydantic-ai Hooks capability for LLM call tracing.

    Returns (hooks, trace_events) where trace_events is a list populated during
    the run. Callers merge this list into the final trace.

    Every tool_call trace entry gets exactly one matching tool_result entry,
    however the call ended (completed / failed). The bug this closes: pydantic-ai
    calls tool_execute_error (not after_tool_execute) when a tool raises --
    confirmed in pydantic_ai/tool_manager.py, the two are mutually exclusive
    on that path -- so without a tool_execute_error hook, a genuinely
    failing tool call previously produced a tool_call entry
    with no outcome at all.

    tool_execute_error's default implementation (AbstractCapability) is
    `raise error` -- if a hook here instead returned a value,
    after_tool_execute would run *again* afterward with that value (verified
    against tool_manager.py's actual call sequence: on_tool_execute_error's
    return, if it doesn't raise, still flows into after_tool_execute), which
    would double the trace entry for one tool call. So this hook records the
    event and then re-raises the original error -- it only adds telemetry,
    it never changes pydantic-ai's existing error-propagation behavior.
    """
    from pydantic_ai.capabilities.hooks import Hooks

    record = record if record is not None else RunRecord()
    trace_events = record.trace_events
    _llm_start = [None]
    # Keyed by tool_call_id, not a single shared slot -- safe if pydantic-ai
    # ever executes multiple tool calls from one turn concurrently.
    _tool_starts: Dict[str, float] = {}

    async def _before_model_request(ctx, request_context):
        _llm_start[0] = time.monotonic()
        return request_context

    async def _after_model_request(ctx, *, request_context, response):
        elapsed = int((time.monotonic() - (_llm_start[0] or time.monotonic())) * 1000)
        _llm_start[0] = None
        trace_events.append({
            "type": "llm_call",
            "model": model,
            "duration_ms": elapsed,
        })
        record.add_response(response)
        return response

    async def _before_tool_execute(ctx, *, call, tool_def, args):
        trace_events.append({
            "type": "tool_call",
            "name": tool_def.name,
            "call_id": call.tool_call_id,
            "args": args,
        })
        _tool_starts[call.tool_call_id] = time.perf_counter()
        return args

    def _pop_tool_duration_ms(call) -> Optional[int]:
        start = _tool_starts.pop(call.tool_call_id, None)
        return int((time.perf_counter() - start) * 1000) if start is not None else None

    async def _after_tool_execute(ctx, *, call, tool_def, args, result):
        # A native tool returns a Kirak error envelope instead of raising (native_tools.py),
        # so a refused or invalid call does not abort the run. Record it as a failed call
        # so monitoring still sees it, as it did when the tool raised.
        error = _envelope_error(result)
        event = {
            "type": "tool_result",
            "name": tool_def.name,
            "call_id": call.tool_call_id,
            "result": str(result)[:500] if result is not None else None,
            "duration_ms": _pop_tool_duration_ms(call),
            "status": "failed" if error is not None else "completed",
        }
        if error is not None:
            event["error"] = error
        trace_events.append(event)
        return result

    async def _on_tool_execute_error(ctx, *, call, tool_def, args, error):
        trace_events.append({
            "type": "tool_result",
            "name": tool_def.name,
            "call_id": call.tool_call_id,
            "result": None,
            "duration_ms": _pop_tool_duration_ms(call),
            "status": "failed",
            "error": _tool_error_message(error),
        })
        raise error  # telemetry only -- never swallow or replace the real error

    # A run-ending tool (KirakAgent.tool(ends_run=True)) runs as an output function, which
    # pydantic-ai reports through the output hooks, not the tool hooks. This records it as
    # the same tool_call / tool_result pair, so the trace reads alike for both kinds. A wrap
    # hook, because a ModelRetry from the function skips the after and error hooks.
    async def _output_process(ctx, *, output_context, output, handler):
        call = output_context.tool_call
        if not output_context.has_function or call is None or ctx.partial_output:
            return await handler(output)
        trace_events.append({
            "type": "tool_call",
            "name": call.tool_name,
            "call_id": call.tool_call_id,
            # The call's own arguments: `output` is the bare value for a one-argument function.
            "args": call.args_as_dict(),
        })
        start = time.perf_counter()
        event = {"type": "tool_result", "name": call.tool_name, "call_id": call.tool_call_id}
        try:
            result = await handler(output)
        except Exception as error:
            trace_events.append({**event, "result": None, "status": "failed",
                                 "duration_ms": int((time.perf_counter() - start) * 1000),
                                 "error": _tool_error_message(error)})
            raise  # telemetry only, as for tools
        trace_events.append({**event, "result": str(result)[:500] if result is not None else None,
                             "status": "completed",
                             "duration_ms": int((time.perf_counter() - start) * 1000)})
        return result

    hooks = Hooks(
        before_model_request=_before_model_request,
        after_model_request=_after_model_request,
        before_tool_execute=_before_tool_execute,
        after_tool_execute=_after_tool_execute,
        tool_execute_error=_on_tool_execute_error,
        output_process=_output_process,
    )
    return hooks, trace_events


# ---------------------------------------------------------------------------
# Public helpers used by KirakAgent
# ---------------------------------------------------------------------------

def build_capabilities(model: str, tool_count: int,
                       token_threshold: Optional[int] = DEFAULT_COMPACTION_TOKEN_THRESHOLD,
                       record: Optional[RunRecord] = None, fallback_model: Optional[str] = None):
    """Build pydantic-ai capabilities for a persistent KirakAgent run.

    Single compaction strategy per model family -- no ProcessHistory fallback.
    Returns (capabilities_list, trace_events) where trace_events is populated
    during the run. Pass record to keep the trace and usage when the run fails.
    """
    hooks, trace_events = _build_kirak_hooks(model, record)
    capabilities = [hooks]
    compaction = _build_compaction(_compaction_model(model, fallback_model), token_threshold)
    if compaction is not None:
        capabilities.append(compaction)
    return capabilities, trace_events


def _compaction_model(model: str, fallback_model: Optional[str]) -> str:
    """The model compaction is chosen for: a provider's own (server-side) compaction only when
    the fallback is that provider too, since a request may go to either; otherwise "", which
    gets the provider-neutral one."""
    if not fallback_model or str(fallback_model).split(":", 1)[0] == str(model).split(":", 1)[0]:
        return model
    return ""


def build_usage_limits(max_turns: Optional[int] = None, max_budget_usd: Optional[float] = None):
    """Public alias for _build_usage_limits."""
    return _build_usage_limits(max_turns, max_budget_usd)


# ---------------------------------------------------------------------------
# Budget enforcement
# ---------------------------------------------------------------------------

def _build_usage_limits(max_turns: Optional[int] = None, max_budget_usd: Optional[float] = None):
    """Build a pydantic-ai UsageLimits from turn cap and/or cost cap.

    cost_limit is enforced by pydantic-ai before each LLM request (accumulated cost
    from prior turns) and after the final request (check_cost in _finalize_result).
    If the model has no pricing data, pydantic-ai emits CostNotFoundWarning and the
    limit is not enforced for that run.
    """
    try:
        from pydantic_ai.usage import UsageLimits
    except ImportError:
        return None

    if max_turns is None and max_budget_usd is None:
        return None

    from decimal import Decimal
    return UsageLimits(
        request_limit=max_turns,
        cost_limit=Decimal(str(max_budget_usd)) if max_budget_usd is not None else None,
    )


# ---------------------------------------------------------------------------
# Usage dict and trace
# ---------------------------------------------------------------------------

def build_usage_dict(usage, record: Optional[RunRecord] = None) -> Dict[str, Any]:
    # cost is Decimal|None -- None when pydantic-ai has no pricing data for the model.
    cost = getattr(usage, "cost", None)
    # The record's per-response details when its hooks saw responses; else the run total's.
    details = record.detail_dict() if record is not None and record.requests else {
        "cached_input_tokens": getattr(usage, "cache_read_tokens", None) or 0,
        "thinking_tokens": _thinking_tokens(usage),
        "thinking_cost_usd": None,
    }
    return {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "total_tokens": (usage.input_tokens or 0) + (usage.output_tokens or 0),
        "requests": getattr(usage, "requests", None),
        "cost_usd": float(cost) if cost else None,
        **details,
    }


def build_trace(result, extra_events: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Build execution trace from hook-captured events plus text parts from messages.

    extra_events contains llm_call, tool_call, and tool_result entries recorded
    by _build_kirak_hooks in chronological order. Text parts (the final model
    output) are extracted from result.new_messages() and appended: a continued
    conversation's history is not part of this run's trace.
    """
    trace = list(extra_events) if extra_events else []
    for msg in result.new_messages():
        if not hasattr(msg, "parts"):
            continue
        for part in msg.parts:
            part_type = type(part).__name__
            if "Text" in part_type:
                content = getattr(part, "content", None)
                if content:
                    trace.append({"type": "text", "content": content})
    return trace


# ---------------------------------------------------------------------------
# Goal-conditioned iteration
# ---------------------------------------------------------------------------

async def _run_with_goal(agent, prompt: str, params: Dict[str, Any], usage_limits, message_history=None, deferred_tool_results=None, attachments=None, **run_extra) -> Any:
    """Run the agent, looping until goal_condition is met or max_iterations reached.

    run_extra is forwarded to agent.run() on every call -- used by KirakAgent.run()
    to pass deps and capabilities without changing the signature of existing callers.
    """
    goal_condition = params.get("goal_condition")
    max_iterations = params.get("max_iterations", 1)
    reviewer_model = params.get("reviewer_model")

    run_kwargs: Dict[str, Any] = {}
    if message_history is not None:
        run_kwargs["message_history"] = message_history
    if usage_limits is not None:
        run_kwargs["usage_limits"] = usage_limits
    if deferred_tool_results is not None:
        run_kwargs["deferred_tool_results"] = deferred_tool_results
    run_kwargs.update(run_extra)

    # A resumed run continues its stored history, which already holds the prompt. pydantic-ai sends
    # a prompt given with the decisions as a new user message after the tool results.
    # Attached files go with the first prompt only: later iterations have them in the history.
    first_prompt = None if deferred_tool_results is not None else ([prompt, *attachments] if attachments else prompt)
    if not goal_condition or max_iterations <= 1:
        return await agent.run(first_prompt, **run_kwargs)

    last_result = None
    for iteration in range(max_iterations):
        result = await agent.run(first_prompt if iteration == 0 else prompt, **run_kwargs)
        last_result = result
        if await _goal_met(result.output, goal_condition, reviewer_model):
            break
        run_kwargs["message_history"] = result.all_messages()
        run_kwargs.pop("deferred_tool_results", None)

    return last_result


# ---------------------------------------------------------------------------
# Compaction strategy
# ---------------------------------------------------------------------------

def _build_compaction(model: str, token_threshold: Optional[int] = DEFAULT_COMPACTION_TOKEN_THRESHOLD):
    """Return compaction capability for the model.

    Provider-native (server-side) for Anthropic and OpenAI. Harness
    TieredCompaction for all other providers (Gemini, etc.). Returns None
    when token_threshold is None (compaction disabled).
    """
    if token_threshold is None:
        return None

    if model.startswith("anthropic:"):
        try:
            from pydantic_ai.models.anthropic import AnthropicCompaction
            return AnthropicCompaction(token_threshold=token_threshold)
        except ImportError:
            pass
    elif model.startswith(("openai:", "openai-responses:")):
        try:
            from pydantic_ai.models.openai import OpenAICompaction
            return OpenAICompaction(token_threshold=token_threshold)
        except ImportError:
            pass
    else:
        try:
            from pydantic_ai_harness.compaction import (
                ClearToolResults, SlidingWindowCompaction, TieredCompaction,
            )
            # TieredCompaction bypasses each tier's own trigger and drives compact()
            # directly, so max_tokens here is only a placeholder the tiers require. How
            # much a tier keeps is a separate budget: without keep_tokens the sliding
            # window falls back to keep_messages=40 and never trims a short conversation.
            # keep_tokens is a floor on the kept suffix, and the first user
            # message and the new turn come on top of it, so it must sit well below the
            # threshold for the trimmed history to fit. preserve_first_user_message is off:
            # the re-inserted first request sits next to the kept one, the two are merged
            # into one request, and that merged request is "first" on the next turn, so
            # every dropped prompt is carried forward and the history grows without bound.
            return TieredCompaction(
                tiers=[
                    ClearToolResults(max_tokens=1),
                    SlidingWindowCompaction(
                        max_tokens=1,
                        keep_tokens=token_threshold // _SLIDING_WINDOW_KEEP_DIVISOR,
                        preserve_first_user_message=False,
                    ),
                ],
                target_tokens=token_threshold,
            )
        except ImportError:
            pass

    return None


async def _goal_met(output: Any, condition: str, reviewer_model: Optional[str]) -> bool:
    """Evaluate whether the goal condition is satisfied by the output via a reviewer agent.

    reviewer_model is required; without it the condition cannot be evaluated safely.
    """
    if not reviewer_model:
        return False
    try:
        from pydantic_ai import Agent
        from pydantic import BaseModel

        class GoalResult(BaseModel):
            met: bool

        from .retrying_model import with_retries
        reviewer = Agent(
            model=with_retries(reviewer_model),
            system_prompt=(
                "Evaluate whether the output satisfies the given condition. "
                "Respond with met=true if yes, met=false if no."
            ),
            output_type=GoalResult,
        )
        result = await reviewer.run(f"Condition: {condition}\nOutput: {output}")
        return result.output.met
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Author/reviewer quality scoring
# ---------------------------------------------------------------------------

async def _review_quality(output: Any, quality_rubric: str, reviewer_model: str) -> Any:
    """Run a reviewer agent that scores the output against the rubric."""
    from pydantic_ai import Agent
    from pydantic import BaseModel

    class ReviewResult(BaseModel):
        score: int
        issues: list

    from .retrying_model import with_retries
    reviewer = Agent(
        model=with_retries(reviewer_model),
        system_prompt=quality_rubric,
        output_type=ReviewResult,
    )
    result = await reviewer.run(f"Review this output:\n{output}")
    return result.output


# ---------------------------------------------------------------------------
# Approval store (Redis-backed, falls back to in-memory)
# ---------------------------------------------------------------------------

_APPROVAL_TTL = 3600  # 1 hour
APPROVALS_MODEL = "ai_approvals"
# Paused runs, when neither Redis nor a database is configured: one process only.
_fallback_store: Dict[str, Any] = {}


def _approval_key(approval_id: str) -> str:
    """'<prefix>:ai:approval:<id>' -- under the app's own Redis prefix, as every Kirak key is."""
    return redis_key("ai", "approval", approval_id)


def _has_db(kirak: Any) -> bool:
    return kirak is not None and getattr(kirak, "db", None) is not None


def _expired(expires_at: Any) -> bool:
    from datetime import datetime, timezone
    if isinstance(expires_at, str):
        expires_at = datetime.fromisoformat(expires_at)
    if expires_at is None:
        return False
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) > expires_at


_STATE_MAC = "_mac"


def _signed_state(approval_id: str, data: Dict[str, Any]) -> Dict[str, Any]:
    """The paused run with a MAC over it and its approval id: the person approves the
    tool calls it lists, so someone who can write its store must not be able to change them."""
    from kirak.core.utils import signing
    return {**data, _STATE_MAC: signing.signature(signing.APPROVAL, [approval_id, data])}


def _verified_state(approval_id: str, stored: Any) -> Optional[Dict[str, Any]]:
    """The stored run without its MAC when the MAC matches; else None, as if it did not exist."""
    from kirak.core.utils import signing
    if not isinstance(stored, dict):
        return None
    data = dict(stored)
    mac = data.pop(_STATE_MAC, None)
    if signing.verify(signing.APPROVAL, [approval_id, data], mac):
        return data
    logger.warning("Paused agent run %s has no valid signature; it is treated as not found", approval_id)
    return None


async def _store_approval(storage, approval_id: str, data: Dict[str, Any], kirak: Any = None) -> None:
    """Persist a paused run in exactly one place: Redis when configured, else the database
    (ai_approvals, so any worker can resume it), else this process's memory. A Redis write that
    fails (Redis down, or an ACL refusing the key) falls back too, and says so in the log.
    Wherever it goes, it carries its MAC (_signed_state)."""
    data = _signed_state(approval_id, data)
    if storage is not None:
        try:
            await storage.set(_approval_key(approval_id), json.dumps(data), ex=_APPROVAL_TTL)
            return
        except Exception as exc:
            logger.warning("Paused agent run %s not stored in Redis (%s); storing it in the %s instead",
                           approval_id, exc, "database" if _has_db(kirak) else "process memory")
    if _has_db(kirak):
        await _store_approval_db(kirak, approval_id, data)
        return
    _fallback_store[approval_id] = {"data": data, "expires_at": time.time() + _APPROVAL_TTL}


def _users_row_id(user_id: Any) -> Optional[str]:
    """The id of the caller's users row, None for a caller without one (system, a guest)."""
    try:
        return str(uuid.UUID(str(user_id)))
    except ValueError:
        return None


async def _store_approval_db(kirak: Any, approval_id: str, data: Dict[str, Any]) -> None:
    from datetime import datetime, timedelta, timezone
    from kirak.core.context import as_system

    now = datetime.now(timezone.utc)
    user_id = data.get("user_id")
    row = {
        "approval_id": approval_id,
        "user_id": _users_row_id(user_id),
        "agent_name": data.get("agent_name"),
        "state": json.dumps(data),
        "expires_at": (now + timedelta(seconds=_APPROVAL_TTL)).isoformat(),
    }
    with as_system():
        # Expired runs are never resumed; each new one clears them away.
        await kirak.destroy(APPROVALS_MODEL, {"expires_at__lt": now.isoformat()})
        await kirak.create(APPROVALS_MODEL, row)


async def _get_approval(storage, approval_id: str, kirak: Any = None) -> Optional[Dict[str, Any]]:
    """Load a paused run from Redis, the database or this process's memory."""
    if storage is not None:
        try:
            raw = await storage.get(_approval_key(approval_id))
            if raw is not None:
                return _verified_state(approval_id, json.loads(raw))
        except Exception as exc:
            logger.warning("Paused agent run %s not read from Redis (%s); trying the fallback store",
                           approval_id, exc)
    if _has_db(kirak):
        from kirak.core.context import as_system
        with as_system():
            result = await kirak.fetch(APPROVALS_MODEL, {"approval_id": approval_id}, limit=1)
        rows = (result or {}).get("data") or []
        if not rows or _expired(rows[0].get("expires_at")):
            return None
        return _verified_state(approval_id, json.loads(rows[0]["state"]))
    entry = _fallback_store.get(approval_id)
    if entry is None:
        return None
    if time.time() > entry["expires_at"]:
        del _fallback_store[approval_id]
        return None
    return _verified_state(approval_id, entry["data"])


async def _delete_approval(storage, approval_id: str, kirak: Any = None) -> bool:
    """Remove approval state. Returns True if this call actually removed it.

    The boolean is the atomic claim: Redis DEL returns the number of keys removed, and a
    database DELETE the number of rows, so exactly one of N concurrent resumes sees True.
    A run is stored in exactly one place (_store_approval), so when Redis does not have it
    or cannot answer, the claim is tried where the fallback would have put it: it can only
    succeed where the run is, once. Database errors propagate -- a claim that cannot be
    confirmed must not let the run proceed.
    """
    if storage is not None:
        try:
            if await storage.delete(_approval_key(approval_id)):
                return True
        except Exception as exc:
            logger.warning("Paused agent run %s not claimed in Redis (%s); trying the fallback store",
                           approval_id, exc)
    if _has_db(kirak):
        from kirak.core.context import as_system
        with as_system():
            result = await kirak.destroy(APPROVALS_MODEL, {"approval_id": approval_id})
        return ((result or {}).get("data") or {}).get("deleted_count") == 1
    return _fallback_store.pop(approval_id, None) is not None


async def read_approval(storage, approval_id: str, *, caller: Any,
                        agent_name: Optional[str] = None, kirak: Any = None) -> Dict[str, Any]:
    """Load and authorize a paused run without claiming it (to show what waits for approval).
    Raises APPROVAL_NOT_FOUND or FORBIDDEN as consume_approval does."""
    from kirak.core.exceptions import KirakException

    state = await _get_approval(storage, approval_id, kirak)
    if state is None:
        raise KirakException("approval_id not found or expired",
                             code="APPROVAL_NOT_FOUND", status_code=404)

    is_system = isinstance(caller, dict) and caller.get("role") == "system"
    if not is_system:
        stored_user_id = state.get("user_id")
        caller_id = (caller or {}).get("id") or (caller or {}).get("user_id")
        if not stored_user_id or stored_user_id != caller_id:
            raise KirakException("Forbidden", code="FORBIDDEN", status_code=403)
    if agent_name is not None and state.get("agent_name") != agent_name:
        raise KirakException("Forbidden", code="FORBIDDEN", status_code=403)
    return state


async def consume_approval(storage, approval_id: str, *, caller: Any,
                           agent_name: Optional[str] = None, kirak: Any = None) -> Dict[str, Any]:
    """Load, authorize, and atomically claim an approval; return its state.

    One guarded path shared by the HTTP resume endpoint and the programmatic
    AI.resume_agent, so neither can diverge into an unchecked resume.

    Raises APPROVAL_NOT_FOUND when the approval is missing/expired, or when a
    concurrent resume already claimed it. Raises FORBIDDEN when caller is not the
    owner or agent_name does not match the one the approval was created for. A
    system caller bypasses the ownership check (a trusted in-process resume).
    """
    from kirak.core.exceptions import KirakException

    state = await read_approval(storage, approval_id, caller=caller, agent_name=agent_name, kirak=kirak)

    # Claim after authz (a rejected resume must not consume the approval)
    # and only proceed if this call won the claim (guards concurrent resumes).
    if not await _delete_approval(storage, approval_id, kirak):
        raise KirakException("approval_id not found or expired",
                             code="APPROVAL_NOT_FOUND", status_code=404)
    return state


def _tool_error_message(error: BaseException) -> str:
    """The failed tool's error for monitoring, with emails and secrets masked (redact_text)."""
    return redact_text(f"{type(error).__name__}: {error}")[:_TOOL_ERROR_MAX_CHARS]


def _envelope_error(result: Any) -> Optional[str]:
    """The redacted message of a Kirak error envelope, or None when result is not one.

    A native tool returns a `{"status": "error", ...}` envelope rather than raising when
    the operation is refused; this reads its message for the tool_result trace.
    """
    if not isinstance(result, dict) or result.get("status") != "error":
        return None
    message = result.get("message") or result.get("error") or "tool error"
    return redact_text(str(message))[:_TOOL_ERROR_MAX_CHARS]

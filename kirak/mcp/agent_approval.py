# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Approving an agent's tool calls over MCP, for an ai.run_agent tool.

When one of the agent's tools needs approval, the run pauses (approval_required). Instead of
returning the approval_id for the model to act on, the server asks the person, with the same
multi round-trip request as a tool's own confirmation (confirmation.py), one form per waiting
tool call:

    call  -> run_agent pauses             -> form for waiting call 1 (+ signed request_state)
    retry -> answer 1                     -> form for call 2 ... (if more are waiting)
    retry -> last answer                  -> resume_agent with each call's decision
                                             -> the result, or a form again if it pauses again

Only the person decides; the model never sees an approval_id it could pass on. request_state
binds the answers so far to the tool, its arguments, the caller and the paused run, and is
signed (HMAC with the JWT secret) with the time it was issued. The paused run is read and
resumed as the caller, so resume_agent's owner check applies as on REST. A run whose calls are
all declined is cancelled, as POST /ai/agents/{name}/resume with approved false does.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any, Dict, List, Mapping, Optional, Tuple

from mcp import types

from kirak.core.context import reset_user_context, set_user_context
from kirak.core.exceptions import KirakException
from kirak.mcp import confirmation
from kirak.mcp.tools import CONFIRMATION_UNAVAILABLE, INTERNAL_ERROR, RUN_AGENT_OP, ServerTool, envelope_result, error_result

AGENT_APPROVAL = "approve_agent_tool"
STATE_PREFIX = "kirak-agent-approval-v1:"
APPROVAL_REQUIRED = "approval_required"
ACCEPTED = "1"
DECLINED = "0"


def is_agent_tool(tool: Optional[ServerTool]) -> bool:
    return tool is not None and tool.ref == RUN_AGENT_OP


def _agent_name(tool: ServerTool, arguments: Mapping[str, Any]) -> Optional[str]:
    return (tool.fixed or {}).get("agent") or arguments.get("agent")


def _signature(secret: str, tool: str, arguments: Mapping[str, Any], caller: Mapping[str, Any],
               approval_id: str, decisions: str, issued_at: int) -> str:
    canonical = json.dumps({"tool": tool, "arguments": arguments, "caller": confirmation.caller_id(caller),
                            "approval_id": approval_id, "decisions": decisions, "issued_at": issued_at},
                           sort_keys=True, default=str)
    return hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()


def _state(tool: str, arguments: Mapping[str, Any], caller: Mapping[str, Any], secret: str,
           approval_id: str, decisions: str) -> str:
    issued_at = int(time.time())
    signature = _signature(secret, tool, arguments, caller, approval_id, decisions, issued_at)
    return f"{STATE_PREFIX}{issued_at}.{approval_id}.{decisions}.{signature}"


def answered(params: types.CallToolRequestParams, tool: str, arguments: Mapping[str, Any],
             caller: Mapping[str, Any], secret: str) -> Optional[Tuple[str, str]]:
    """(approval_id, decisions including this answer) when this call answers a form this server
    issued for this tool, arguments and caller; else None (an ordinary call)."""
    answer = (params.input_responses or {}).get(AGENT_APPROVAL)
    state = params.request_state
    if not isinstance(answer, types.ElicitResult) or not isinstance(state, str) or not state.startswith(STATE_PREFIX):
        return None
    parts = state[len(STATE_PREFIX):].split(".")
    if len(parts) != 4 or not parts[0].isdigit() or set(parts[2]) - {ACCEPTED, DECLINED}:
        return None
    issued, approval_id, decisions, signature = int(parts[0]), parts[1], parts[2], parts[3]
    age = time.time() - issued
    if age > confirmation.CONFIRMATION_TTL_SECONDS or age < -confirmation.CLOCK_SKEW_SECONDS:
        return None
    expected = _signature(secret, tool, arguments, caller, approval_id, decisions, issued)
    if not hmac.compare_digest(signature, expected):
        return None
    return approval_id, decisions + (ACCEPTED if answer.action == "accept" else DECLINED)


def _paused(result: types.CallToolResult) -> Optional[str]:
    """The approval_id of a run that paused for approval, or None."""
    if result.is_error:
        return None
    data = (result.structured_content or {}).get("data")
    if isinstance(data, dict) and data.get("status") == APPROVAL_REQUIRED:
        return data.get("approval_id")
    return None


def _form(tool: str, agent: Optional[str], call: Mapping[str, Any], state: str) -> types.InputRequiredResult:
    args = call.get("args")
    shown = args if isinstance(args, str) else json.dumps(args, default=str)
    if len(shown) > confirmation.MAX_ARGUMENTS_SHOWN:
        shown = shown[:confirmation.MAX_ARGUMENTS_SHOWN] + "..."
    who = f"The agent '{agent}'" if agent else "The agent"
    message = f"{who} (tool '{tool}') wants to run '{call.get('tool_name')}'. Allow it?\nArguments: {shown}"
    form = types.ElicitRequest(params=types.ElicitRequestFormParams(
        message=message,
        requested_schema={"type": "object", "properties": {}},
    ))
    return types.InputRequiredResult(input_requests={AGENT_APPROVAL: form}, request_state=state)


async def _as_caller(caller: Mapping[str, Any], call: Any) -> Any:
    token = set_user_context(dict(caller))
    try:
        return await call()
    finally:
        reset_user_context(token)


async def _waiting_calls(kirak: Any, approval_id: str, agent: Optional[str],
                         caller: Mapping[str, Any]) -> List[Dict[str, Any]]:
    return await _as_caller(caller, lambda: kirak.ai.pending_approval(approval_id, agent))


async def ask_or_return(kirak: Any, ctx: Any, tool: ServerTool, name: str, arguments: Mapping[str, Any],
                        caller: Mapping[str, Any], secret: str, result: types.CallToolResult) -> Any:
    """The result as it is, unless the run paused for approval: then the form for its first
    waiting tool call."""
    approval_id = _paused(result)
    if approval_id is None:
        return result
    if not confirmation.can_ask(getattr(ctx, "protocol_version", None)):
        return error_result(CONFIRMATION_UNAVAILABLE,
                            f"The agent behind '{name}' needs a person to approve a tool call, which needs an MCP "
                            f"client on protocol {confirmation.MULTI_ROUND_TRIP_PROTOCOL} or newer")
    agent = _agent_name(tool, arguments)
    try:
        calls = await _waiting_calls(kirak, approval_id, agent, caller)
    except KirakException as e:
        return error_result(e.code or INTERNAL_ERROR, e.message, e.status_code, e.details)
    if not calls:
        return error_result(INTERNAL_ERROR, f"The agent behind '{name}' paused with no tool call to approve")
    return _form(name, agent, calls[0], _state(name, arguments, caller, secret, approval_id, ""))


async def continue_run(kirak: Any, ctx: Any, tool: ServerTool, name: str, arguments: Mapping[str, Any],
                       caller: Mapping[str, Any], secret: str, approval_id: str, decisions: str) -> Any:
    """After an answer: the form for the next waiting call, or the resumed run's result."""
    agent = _agent_name(tool, arguments)
    try:
        calls = await _waiting_calls(kirak, approval_id, agent, caller)
        if len(decisions) < len(calls):
            state = _state(name, arguments, caller, secret, approval_id, decisions)
            return _form(name, agent, calls[len(decisions)], state)
        chosen = {call["tool_call_id"]: decision == ACCEPTED for call, decision in zip(calls, decisions)}
        envelope = await _as_caller(caller, lambda: kirak.ai.resume_agent(approval_id, agent, decisions=chosen))
    except KirakException as e:
        return error_result(e.code or INTERNAL_ERROR, e.message, e.status_code, e.details)
    return await ask_or_return(kirak, ctx, tool, name, arguments, caller, secret, envelope_result(tool, envelope))

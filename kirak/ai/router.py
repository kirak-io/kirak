# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""AI module router - REST API endpoints.

All generative operations go through /agents/{name}/run.
Streaming is requested via "stream": true in the request body.
"""

import asyncio
import json
from typing import Any, AsyncGenerator, Dict

from fastapi import APIRouter, Body, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ..auth.operations.get_current_user import require_access, resolve_caller
from ..core import access_levels
from ..core.error_response import create_success_response
from ..core.exceptions import KirakException
from ..core.route_operation import route_answer, route_operation
from .ai import _OWN_KEYS, run_budget


_AGENT_RUN_RATE = 10   # req/min per user for agent run endpoints
_ONE_SHOT_RATE = 60    # req/min per user for the prompt endpoint
# A streamed run whose model stream ended before the provider's final event.
_STREAM_INCOMPLETE = "STREAM_INCOMPLETE"


async def _check_ai_rate_limit(
    request: Request,
    operation: str,
    max_requests: int,
    window_seconds: int,
    current_user: dict = None,
):
    """Check per-user rate limit for an AI operation. Returns (response|None, headers).

    Uses Redis when KIRAK_REDIS_URL is set, falls back to DB, fails open if neither.
    """
    from kirak.core.utils import crud_rate_limit
    user_id = (current_user or {}).get("user_id") or (current_user or {}).get("id")
    if user_id is not None:
        key = f"ai:{operation}:user:{user_id}"
    else:
        key = f"ai:{operation}:ip:{crud_rate_limit.request_client_ip(request)}"

    db = None
    try:
        db = request.app.state.db
    except Exception:
        pass

    return await crud_rate_limit.enforce_rate_limit(key, max_requests, window_seconds, db=db)


async def _run_agent_stream(ai, params: Dict[str, Any], current_user=None) -> AsyncGenerator[str, None]:
    """Yield SSE events for a streaming agent run via KirakAgent._agent.run_stream()."""
    import time
    from uuid import uuid4

    from pydantic_ai import DeferredToolRequests
    from pydantic_ai.exceptions import ModelAPIError

    from .agent_loop import RunRecord, build_capabilities, build_usage_dict, build_usage_limits, model_used
    from .attachments import load_attachments, user_prompt
    from .ai import _enqueue_ai_monitoring, pause_run
    from .deps import KirakDeps
    from .provider import to_kirak_error
    from .sessions import CONVERSATION_TTL_SECONDS, open_conversation
    from ..core.context import user_context

    prompt = params.get("prompt") or params.get("message", "")
    agent_name = params.get("agent") if isinstance(params.get("agent"), str) else None

    if not prompt:
        yield f"data: {json.dumps({'type': 'error', 'message': 'prompt is required'})}\n\n"
        return
    if not agent_name:
        yield f"data: {json.dumps({'type': 'error', 'message': 'agent name is required'})}\n\n"
        return

    ka = ai.ensure_agent(agent_name)
    if ka is None:
        yield f"data: {json.dumps({'type': 'error', 'message': f'No agent: {agent_name!r}'})}\n\n"
        return

    defn = ka.defn
    try:
        max_budget_usd = run_budget(defn, params)
    except KirakException as e:
        yield f"data: {json.dumps({'type': 'error', 'code': e.code, 'message': e.message})}\n\n"
        return
    extra = {k: v for k, v in params.items() if k not in _OWN_KEYS}
    deps = KirakDeps(
        current_user=current_user or {},
        kirak=ai._kirak_instance,
        extra_context=params.get("instructions", "") or params.get("extra_context", ""),
        context={**extra, **(params.get("context") or {})},
        bearer_token=params.get("_bearer_token", ""),
        client_ip=params.get("_client_ip", ""),
    )

    _redis = None
    try:
        from kirak.core.utils.redis_client import get_redis_client
        _redis = await get_redis_client()
    except Exception:
        pass

    try:
        conversation_id, _conv_store, conv_history = await open_conversation(
            ai, defn.conversation, params, current_user, redis=_redis)
    except KirakException as e:
        yield f"data: {json.dumps({'type': 'error', 'code': e.code, 'message': e.message})}\n\n"
        return
    conversation_new = conversation_id is not None and conv_history is None
    # A resumed run continues from the history it paused with.
    restored_history = params.get("_deferred_message_history")
    effective_history = restored_history if restored_history is not None else conv_history

    tool_count = len(list(ka._agent._function_toolset.tools))
    # Kept here so a failed stream still records the usage of the requests that completed.
    record = RunRecord()
    capabilities, _ = build_capabilities(defn.model, tool_count, ka._compaction_token_threshold, record,
                                         defn.fallback_model)

    run_kwargs: Dict[str, Any] = {
        "deps": deps,
        "capabilities": capabilities,
        # A tool that needs approval ends the run with the calls it waits on, rather than the
        # error a stream otherwise raises: the run pauses and a resume continues it.
        "output_type": ka.output_types(defn.output_schema or str, DeferredToolRequests),
    }
    if effective_history is not None:
        run_kwargs["message_history"] = effective_history
    usage_limits = build_usage_limits(defn.max_turns, max_budget_usd)
    if usage_limits is not None:
        run_kwargs["usage_limits"] = usage_limits
    dtr = params.get("_deferred_tool_results")
    if dtr is not None:
        run_kwargs["deferred_tool_results"] = dtr
    # A resumed run continues its stored history, which already holds the prompt and its files.
    model_prompt = None
    if dtr is None:
        try:
            files = await load_attachments(ai, params.get("attachments"), defn.model, current_user)
        except KirakException as e:
            yield f"data: {json.dumps({'type': 'error', 'code': e.code, 'message': e.message})}\n\n"
            return
        model_prompt = user_prompt(prompt, files)

    run_id = str(uuid4())
    start = time.monotonic()
    try:
        # Tools run as the caller: their Kirak calls must not inherit another identity.
        with user_context(current_user or {}):
            async with ka._agent.run_stream(model_prompt, **run_kwargs) as result:
                async for delta in result.stream_text(delta=True):
                    yield f"data: {json.dumps({'type': 'text_delta', 'content': delta})}\n\n"
                output = await result.get_output()
                if isinstance(output, DeferredToolRequests):
                    approval_id = await pause_run(ai, params, agent_name, prompt, current_user, conversation_id,
                                                  conversation_new, result.all_messages(), output.approvals, _redis)
                    _enqueue_ai_monitoring(ai, run_id, model_used(defn, record), agent_name, conversation_id,
                                           current_user, None, [], start, "pending_approval", None)
                    pending = [{"tool_call_id": c.tool_call_id, "tool_name": c.tool_name, "args": c.args_as_dict()}
                               for c in output.approvals]
                    yield "data: " + json.dumps({"type": "approval_required", "approval_id": approval_id,
                                                 "pending": pending}) + "\n\n"
                    return
            # After the block: pydantic-ai hands the last streamed response to the hooks (and so to
            # record, with its thinking cost and model) only when the stream closes.
            if result.response.state == "incomplete":
                # The provider's stream ended before its final event, so the answer is cut off:
                # not reported as done, and not kept in the conversation for the next turn.
                _enqueue_ai_monitoring(ai, run_id, model_used(defn, record), agent_name, conversation_id,
                                       current_user, record.usage_dict(), [], start, "failed", _STREAM_INCOMPLETE)
                yield "data: " + json.dumps({"type": "error", "code": _STREAM_INCOMPLETE,
                                             "message": "The model's answer was cut off: its stream ended early. "
                                                        "Run the agent again."}) + "\n\n"
                return
            usage_dict = build_usage_dict(result.usage, record)
            if conversation_id and _conv_store is not None:
                try:
                    ttl = getattr(ai.config, "conversation_ttl_seconds", CONVERSATION_TTL_SECONDS)
                    await _conv_store.save(conversation_id, result.all_messages(), ttl)
                except Exception:
                    pass
            # Streaming runs run_stream directly, bypassing the agent-loop tool hooks, so no
            # per-tool trace is available; record the run-level usage only (empty trace).
            _enqueue_ai_monitoring(ai, run_id, model_used(defn, record), agent_name, conversation_id,
                                   current_user, usage_dict, [], start, "completed", None)
            yield "data: " + json.dumps({
                "type": "done",
                "usage": {
                    "input_tokens": usage_dict["input_tokens"],
                    "output_tokens": usage_dict["output_tokens"],
                    "thinking_tokens": usage_dict["thinking_tokens"],
                    "cached_input_tokens": usage_dict["cached_input_tokens"],
                    "cost_usd": usage_dict["cost_usd"],
                    "thinking_cost_usd": usage_dict["thinking_cost_usd"],
                },
                **({"conversation_id": conversation_id} if conversation_id else {}),
            }) + "\n\n"
    except (asyncio.CancelledError, GeneratorExit):
        # The client left: Starlette cancels the stream (or closes the generator). The run is not
        # an Exception, so record it here with the requests it completed, then let it stop.
        _enqueue_ai_monitoring(ai, run_id, model_used(defn, record), agent_name, conversation_id,
                               current_user, record.usage_dict(), [], start, "failed", "CLIENT_DISCONNECTED")
        raise
    except ModelAPIError as e:
        # Provider HTTP error, timeout or unreachable. Mapped without emitting the
        # provider's raw body (which can echo the key); same as the non-streamed path.
        provider_exc = to_kirak_error(e, defn.model, ai.logger)
        _enqueue_ai_monitoring(ai, run_id, model_used(defn, record), agent_name, conversation_id,
                               current_user, record.usage_dict(), [], start, "failed", provider_exc.code)
        yield f"data: {json.dumps({'type': 'error', 'code': provider_exc.code, 'message': provider_exc.message})}\n\n"
    except Exception as e:
        _enqueue_ai_monitoring(ai, run_id, model_used(defn, record), agent_name, conversation_id,
                               current_user, record.usage_dict(), [], start, "failed", "AGENT_ERROR")
        yield f"data: {json.dumps({'type': 'error', 'message': str(e)})}\n\n"


def _client_ip(ai, request: Request) -> str:
    from ..core.utils.crud_rate_limit import app_client_ip
    return app_client_ip(request, ai._kirak_instance)


def check_streamable(defn) -> None:
    """400 STREAM_NOT_SUPPORTED for an agent whose checks judge the whole output (goal loop,
    quality review, require_tool_use): a stream has sent the output before they could run."""
    checks = [name for name, on in (("goal_condition", defn.goal_condition),
                                    ("quality_rubric", defn.quality_rubric),
                                    ("require_tool_use", defn.require_tool_use)) if on]
    if checks:
        raise KirakException(
            f"Agent '{defn.name}' cannot stream: {', '.join(checks)} judge the whole output. Run it without stream.",
            code="STREAM_NOT_SUPPORTED", status_code=400)


async def _resume_run(
    ai,
    payload: Dict[str, Any],
    agent_name: str,
    current_user: Dict[str, Any],
    bearer_token: str = "",
    client_ip: str = "",
):
    """Resume logic for /agents/{name}/resume. With "stream": true an approved run continues as
    a stream, the way POST /agents/{name}/run streams; a decline answers JSON either way."""
    from kirak.core.utils.redis_client import get_redis_client
    from .agent_loop import consume_approval

    approval_id = payload.get("approval_id")
    if not approval_id:
        raise KirakException("approval_id is required", code="MISSING_APPROVAL_ID", status_code=400)

    storage = None
    try:
        storage = await get_redis_client()
    except Exception:
        pass

    state = await consume_approval(storage, approval_id, caller=current_user, agent_name=agent_name,
                                   kirak=ai._kirak_instance)

    if not payload.get("approved", False):
        return JSONResponse(content=create_success_response(data={"status": "cancelled"}))

    from pydantic_ai.messages import ModelMessagesTypeAdapter
    from pydantic_ai.capabilities.deferred_tool_handler import DeferredToolResults

    history = ModelMessagesTypeAdapter.validate_json(state["message_history"])
    approvals = {call["tool_call_id"]: True for call in state.get("pending_approvals", [])}
    dtr = DeferredToolResults(approvals=approvals)

    resumed_params = {
        **state["original_params"],
        "_bearer_token": bearer_token,  # fresh token from resume request, not stored (possibly expired) one
        "_client_ip": client_ip,
        "prompt": state["prompt"],
        "_deferred_tool_results": dtr,
        "_deferred_message_history": history,
    }
    if payload.get("stream"):
        return StreamingResponse(_run_agent_stream(ai, resumed_params, current_user), media_type="text/event-stream")
    # A failed run raises (the global handler renders it); a result is a success envelope.
    result = await ai.run_agent(resumed_params)
    return JSONResponse(content=result, status_code=result.get("statusCode", 200))


# GET /agents answers with the agent files' definitions (route_answer)
_AGENT_LIST = {"type": "array", "items": {
    "type": "object",
    "required": ["name", "description", "model", "conversation", "input_schema"],
    "properties": {
        "name": {"type": "string", "examples": ["support"]},
        "description": {"type": "string", "examples": ["Answers questions about orders."]},
        "model": {"type": "string", "examples": ["openai:gpt-5-mini"]},
        "conversation": {"type": "boolean", "description": "Whether a run continues a conversation."},
        "input_schema": {"type": "object", "description": "The JSON Schema of the agent's input.",
                         "examples": [{"type": "object", "properties": {"message": {"type": "string"}}}]},
    },
}}

def get_router(ai):
    """Create FastAPI router for AI module."""
    router = APIRouter()

    async def require_auth(request: Request) -> Dict[str, Any]:
        """The signed-in caller (any credential Kirak accepts), or 401."""
        caller = await resolve_caller(ai.auth, request)
        require_access(access_levels.USER, caller)
        return caller

    @router.post("/prompt", openapi_extra=route_operation("ai.prompt"))
    async def run_prompt(
        request: Request,
        payload: Dict[str, Any] = Body(...),
        current_user: Dict[str, Any] = Depends(require_auth),
    ):
        """Simple one-shot LLM call. No tools, no history, no agent definition required.

        Response: {"statusCode": 200, "status": "success", "data": {"output": "...", "model": "...", "usage": {...}}}
        """
        rl_response, _ = await _check_ai_rate_limit(
            request, "prompt", _ONE_SHOT_RATE, 60, current_user
        )
        if rl_response is not None:
            return rl_response
        result = await ai.prompt(payload)
        return JSONResponse(result)

    @router.get("/agents", openapi_extra=route_answer(_AGENT_LIST))
    async def list_agents():
        """List all registered agent definitions."""
        return JSONResponse(create_success_response(data=[
            {
                "name": defn.name,
                "description": defn.description,
                "model": defn.model,
                "conversation": defn.conversation,
                "input_schema": defn.input_schema,
            }
            for defn in ai.agent_definitions().values()
        ]))

    # Routes come from the agent files, not from the agents built so far: registering a tool in
    # on_kirak_ready builds that agent before this runs, and the others are built on first use
    for defn in ai.agent_definitions().values():
        _register_agent_routes(router, ai, defn)

    return router


def _build_access_dep(ai, access: str):
    """A FastAPI dependency: the caller, refused (401 / 403) below the agent's access level.
    A Guest agent still resolves the caller, so a signed-in user's conversation is theirs."""
    async def caller_with_access(request: Request) -> Dict[str, Any]:
        caller = await resolve_caller(ai.auth, request)
        require_access(access, caller)
        return caller
    return caller_with_access


def _run_keys() -> frozenset:
    """Body keys consumed by the run protocol; an agent's input_schema describes the rest.

    Includes every catalog param of ai.run_agent (agent, prompt, conversation_id, ...) plus
    the accepted aliases so that none of them leak into the validation body.
    """
    from ..catalog.assemble import find_operation
    operation = find_operation("ai.run_agent")
    return frozenset(p.name for p in operation.params) | {
        "stream",
        "message",       # alias for prompt
        "extra_context", # alias for instructions
    }


def _check_input(defn, payload: Dict[str, Any]) -> None:
    """400 VALIDATION_ERROR when the body breaks the agent's input_schema; nothing runs."""
    if not defn.input_schema:
        return
    import jsonschema

    run_keys = _run_keys()
    body = {k: v for k, v in payload.items() if k not in run_keys}
    errors = [
        {"field": "/".join(str(p) for p in e.absolute_path), "message": e.message}
        for e in jsonschema.Draft7Validator(defn.input_schema).iter_errors(body)
    ]
    if errors:
        raise KirakException(f"Request body does not match the input_schema of agent '{defn.name}'",
                             code="VALIDATION_ERROR", status_code=400, details={"errors": errors})


def _register_agent_routes(router, ai, defn):
    """Mount run, resume, and metadata routes for a single agent definition."""
    name = defn.name
    rate = defn.rate_limit_per_minute
    auth_dep = _build_access_dep(ai, defn.access)

    def _make_run(agent_name, rate_limit):
        async def run_named_agent(
            request: Request,
            payload: Dict[str, Any] = Body(...),
            current_user: Dict[str, Any] = Depends(auth_dep),
        ):
            rl_response, rl_headers = await _check_ai_rate_limit(
                request, f"agent:{agent_name}", rate_limit, 60, current_user
            )
            if rl_response is not None:
                return rl_response
            _check_input(defn, payload)

            auth_header = request.headers.get("Authorization", "")
            bearer = auth_header[7:].strip() if auth_header.startswith("Bearer ") else ""
            # Last, and the body's own "_" keys dropped: a body must not pick another agent than
            # this route's (whose access check just ran) or set the private run keys
            # (_conversation_id, _bearer_token, ...).
            body = {k: v for k, v in payload.items() if not k.startswith("_")}
            params = {**body, "agent": agent_name, "_bearer_token": bearer, "_client_ip": _client_ip(ai, request)}

            if payload.get("stream"):
                check_streamable(defn)
                run_budget(defn, params)  # a 400 now, not an error event once streaming
                return StreamingResponse(
                    _run_agent_stream(ai, params, current_user),
                    media_type="text/event-stream",
                )

            result = await ai.run_agent(params)
            return JSONResponse(result)
        run_named_agent.__name__ = f"run_agent_{agent_name}"
        return run_named_agent

    def _make_resume(agent_name):
        async def resume_named_agent(
            request: Request,
            payload: Dict[str, Any] = Body(...),
            current_user: Dict[str, Any] = Depends(auth_dep),
        ):
            if payload.get("stream"):
                # Before the approval is claimed, so a refused stream leaves it to resume without.
                check_streamable(defn)
            auth_header = request.headers.get("Authorization", "")
            bearer = auth_header[7:].strip() if auth_header.startswith("Bearer ") else ""
            return await _resume_run(ai, payload, agent_name, current_user, bearer, _client_ip(ai, request))
        resume_named_agent.__name__ = f"resume_agent_{agent_name}"
        return resume_named_agent

    def _make_metadata(d):
        async def agent_metadata():
            return JSONResponse(create_success_response(data={
                "name": d.name,
                "description": d.description,
                "model": d.model,
                "input_schema": d.input_schema,
                "conversation": d.conversation,
                "max_turns": d.max_turns,
                "require_tool_use": d.require_tool_use,
                "tools": [
                    {"operation": t.operation, "name": t.name}
                    for t in d.tools
                ],
                "toolsets": [
                    {"name": ts.name, "url": ts.url, "kind": "external" if ts.url else "kirak"}
                    for ts in d.toolsets
                ],
            }))
        agent_metadata.__name__ = f"agent_metadata_{d.name}"
        return agent_metadata

    router.post(f"/agents/{name}/run", tags=["agents"], openapi_extra=route_operation("ai.run_agent", "agent"))(_make_run(name, rate))
    router.post(f"/agents/{name}/resume", tags=["agents"])(_make_resume(name))
    router.get(f"/agents/{name}", tags=["agents"])(_make_metadata(defn))

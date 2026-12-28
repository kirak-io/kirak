# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Monitoring REST API router.

All endpoints except /ping require a static bearer token
(KIRAK_MONITORING_INGESTION_KEY) -- a shared secret for an external
scraper/daemon, not a per-user API key, so there's no centralized
JWT/role-based dependency to reuse here.
"""

import hmac
import math
import platform
from typing import TYPE_CHECKING, Any, Dict, Literal, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from ..core.exceptions import KirakException
from ..core.manifest import MONITORING_SINK_SQLITE
from ..core.route_operation import route_answer
from .alerts import InvalidCheck, evaluate_checks
from .metrics_text import render_openmetrics

if TYPE_CHECKING:
    from .monitoring import MonitoringModule

# The OpenMetrics text format's media type (the body ends with "# EOF").
OPENMETRICS_MEDIA_TYPE = "application/openmetrics-text; version=1.0.0; charset=utf-8"
DEFAULT_SUMMARY_WINDOW_SECONDS = 300
DEFAULT_RECENT_REQUESTS_LIMIT = 20
# Every bucket is allocated in memory, so window_seconds / bucket_seconds must be
# capped. Far above any chart's needs (the default bucket size gives ~30 buckets).
MAX_TIMESERIES_BUCKETS = 1000
# The app keeps no records to read: monitoring.sinks has no "sqlite".
NO_STORE = "MONITORING_NO_STORE"


# What the routes answer with (route_answer): plain JSON, not the success envelope. Times are Unix
# seconds; durations milliseconds.
def _object(properties: Dict[str, Any], required: Any = None) -> Dict[str, Any]:
    return {"type": "object", "required": list(required if required is not None else properties),
            "properties": properties}


def _windowed(key: str, item: Dict[str, Any]) -> Dict[str, Any]:
    """{window_seconds, <key>: [item, ...]}"""
    return route_answer(_object({"window_seconds": _WINDOW, key: {"type": "array", "items": item}}), envelope=False)


_USD = {"type": "number", "description": "US dollars.", "examples": [0.0123]}
_NULLABLE_NUMBER = {"type": ["number", "null"]}
_NULLABLE_STRING = {"type": ["string", "null"]}
_COUNT = {"type": "integer", "examples": [120]}
_WINDOW = {"type": "integer", "description": "The window read, in seconds.", "examples": [300]}
_TIME = {"type": "number", "description": "Unix time.", "examples": [1788000000.5]}
_MS = {"type": "number", "examples": [42.5]}
_NULLABLE_MS = {"type": ["number", "null"], "description": "Null without a timed sample.", "examples": [42.5]}
_RATE = {"type": "number", "description": "0 to 1.", "examples": [0.02]}
_REQUEST = _object({
    "request_id": _NULLABLE_STRING, "method": {"type": "string", "examples": ["GET"]},
    "route": {"type": "string", "examples": ["/users/fetch"]}, "path": _NULLABLE_STRING,
    "status_code": {"type": "integer", "examples": [200]}, "duration_ms": _MS, "created_at": _TIME,
}, required=("method", "route", "status_code", "duration_ms", "created_at"))
_AI_RUN = _object({
    "run_id": {"type": "string"}, "agent_name": _NULLABLE_STRING, "model": _NULLABLE_STRING,
    "provider": _NULLABLE_STRING, "input_tokens": {"type": ["integer", "null"]},
    "output_tokens": {"type": ["integer", "null"]}, "total_tokens": {"type": ["integer", "null"]},
    "thinking_tokens": {"type": ["integer", "null"]}, "cached_input_tokens": {"type": ["integer", "null"]},
    "thinking_cost_usd": {**_USD, "type": ["number", "null"]}, "cost_usd": {**_USD, "type": ["number", "null"]}, "duration_ms": _NULLABLE_MS,
    "turns": {"type": ["integer", "null"]}, "tool_call_count": {"type": ["integer", "null"]},
    "status": {"type": "string", "description": "completed, failed or pending_approval.",
               "examples": ["completed"]},
    "error_code": _NULLABLE_STRING, "conversation_id": _NULLABLE_STRING, "user_id": _NULLABLE_STRING,
    "created_at": _TIME,
}, required=("run_id", "status", "created_at"))
_USAGE_GROUP = {
    "run_count": _COUNT, "total_cost_usd": _USD, "avg_cost_usd": _USD, "total_tokens": _COUNT,
    "error_rate": _RATE, "avg_duration_ms": _NULLABLE_MS, "p95_duration_ms": _NULLABLE_MS, "last_run": _TIME,
}
_PERCENTILE_NOTE = "0 with no requests in the window."

_PING = route_answer(_object({"status": {"type": "string", "enum": ["ok"]}}), envelope=False)
_HEALTH = route_answer(_object({
    "sinks": {"type": "array", "items": {"type": "string"}, "examples": [["stdout", "sqlite"]]},
    "sqlite_reachable": {"type": ["boolean", "null"], "description": "Null without the sqlite sink."},
    **{name: {"type": "integer", "examples": [0]} for name in (
        "request_queue_depth", "log_queue_depth", "request_dropped_count", "log_dropped_count",
        "ai_queue_depth", "ai_dropped_count", "mcp_queue_depth", "mcp_dropped_count",
        "integration_queue_depth", "integration_dropped_count", "audit_queue_depth", "audit_dropped_count")},
    "flush_running": {"type": "boolean", "description": "False once the background writer has ended."},
    "db_size_bytes": {"type": ["integer", "null"], "description": "Null without the sqlite sink."},
    "max_db_size_mb": {"type": ["number", "null"], "examples": [500]},
    "python_version": {"type": "string", "examples": ["3.13.1"]},
}), envelope=False)
_SUMMARY = route_answer(_object({
    "window_seconds": _WINDOW, "request_count": _COUNT, "rps": {"type": "number", "examples": [0.4]},
    "rps_change_pct": {**_NULLABLE_NUMBER, "examples": [12.5], "description": "Against the window before; null without "
                       "traffic to compare."},
    "error_rate": {**_RATE, "description": "5xx answers, 0 to 1."}, "error_count": _COUNT,
    "error_rate_change_pp": {**_NULLABLE_NUMBER, "examples": [-0.01]},
    "p50_duration_ms": {**_MS, "description": _PERCENTILE_NOTE},
    "p95_duration_ms": {**_MS, "description": _PERCENTILE_NOTE},
    "p99_duration_ms": {**_MS, "description": _PERCENTILE_NOTE},
    "p95_change_pct": {**_NULLABLE_NUMBER, "examples": [-4.0]},
}), envelope=False)
_TRACE = route_answer(_object({
    "request": {"type": ["object", "null"], "description": "Null when the request id is unknown.",
                "properties": {**_REQUEST["properties"], "req_bytes": {"type": ["integer", "null"]},
                               "resp_bytes": {"type": ["integer", "null"]}, "user_id": _NULLABLE_STRING}},
    "steps": {"type": "array", "items": _object({
        "module": _NULLABLE_STRING, "step": _NULLABLE_STRING, "duration_ms": _NULLABLE_MS,
        "status": _NULLABLE_STRING, "cache_status": _NULLABLE_STRING, "db_duration_ms": _NULLABLE_MS,
        "provider_duration_ms": _NULLABLE_MS, "created_at": _TIME}, required=("created_at",))},
    "errors": {"type": "array", "items": _object({
        "exception": _NULLABLE_STRING, "traceback": _NULLABLE_STRING, "created_at": _TIME},
        required=("created_at",))},
    "logs": {"type": "array", "items": _object({
        "logger": _NULLABLE_STRING, "level": _NULLABLE_STRING, "message": _NULLABLE_STRING, "created_at": _TIME},
        required=("created_at",))},
}), envelope=False)
_ALERTS = route_answer(_object({"results": {"type": "array", "items": _object({
    "id": {"examples": ["rule_abc"]},
    "breaching": {"type": "boolean"},
    "value": {**_NULLABLE_NUMBER, "description": "The metric read; null for health, or a percentile "
              "without samples.", "examples": [0.01]},
    "sample_count": {"type": ["integer", "null"], "examples": [120]},
})}}), envelope=False)
_ROUTES = _windowed("routes", _object({
    "route": {"type": "string", "examples": ["users/fetch"]}, "method": {"type": "string", "examples": ["GET"]},
    "request_count": _COUNT, "error_count": _COUNT, "avg_duration_ms": _MS, "p95_duration_ms": _MS,
    "p99_duration_ms": _MS, "last_seen": _TIME,
}))
_TIMESERIES = route_answer(_object({
    "window_seconds": _WINDOW, "bucket_seconds": {"type": "integer", "examples": [10]},
    "buckets": {"type": "array", "items": _object({
        "bucket_start": _TIME, "request_count": _COUNT, "avg_duration_ms": _MS, "error_count": _COUNT,
        "error_rate": _RATE})},
}), envelope=False)
_HISTOGRAM = route_answer(_object({
    "window_seconds": _WINDOW, "total_count": _COUNT,
    "buckets": {"type": "array", "items": _object({
        "min_ms": {"type": "number", "examples": [0]},
        "max_ms": {**_NULLABLE_NUMBER, "description": "Null for the last, open bucket.", "examples": [25]},
        "count": _COUNT})},
}), envelope=False)
_RECENT_REQUESTS = _windowed("requests", _REQUEST)
_AI_SUMMARY = route_answer(_object({
    "window_seconds": _WINDOW, "run_count": _COUNT, "completed_count": _COUNT, "failed_count": _COUNT,
    "error_rate": _RATE, "total_cost_usd": _USD, "total_input_tokens": _COUNT,
    "total_output_tokens": _COUNT, "total_tokens": _COUNT, "total_thinking_tokens": _COUNT,
    "total_cached_input_tokens": _COUNT, "total_thinking_cost_usd": _USD,
    "avg_cost_usd": {**_USD, "type": ["number", "null"], "description": "Null with no runs."},
    "avg_duration_ms": _NULLABLE_MS, "p95_duration_ms": _NULLABLE_MS,
}), envelope=False)
_AI_COST = route_answer(_object({
    "window_seconds": _WINDOW, "bucket_seconds": {"type": "integer", "examples": [10]},
    "buckets": {"type": "array", "items": _object({
        "bucket_start": _TIME, "run_count": _COUNT, "cost_usd": _USD, "input_tokens": _COUNT,
        "output_tokens": _COUNT, "error_count": _COUNT})},
}), envelope=False)
_AI_AGENTS = _windowed("agents", _object({
    "agent_name": {**_NULLABLE_STRING, "description": "Null for runs of no named agent."}, **_USAGE_GROUP}))
_AI_MODELS = _windowed("models", _object({
    "model": _NULLABLE_STRING, "provider": _NULLABLE_STRING, **_USAGE_GROUP}))
_AI_TOOLS = _windowed("tools", _object({
    "tool_name": {"type": "string", "examples": ["lookup_order"]}, "call_count": _COUNT,
    "failed_count": _COUNT, "blocked_count": _COUNT, "success_rate": _RATE,
    "avg_duration_ms": _NULLABLE_MS, "p95_duration_ms": _NULLABLE_MS}))
_AI_RUNS = _windowed("runs", _AI_RUN)
_AI_RUN_DETAIL = route_answer(_object({
    "run": {**_AI_RUN, "type": ["object", "null"], "description": "Null when the run id is unknown."},
    "tool_calls": {"type": "array", "items": _object({
        "tool_name": {"type": "string"}, "duration_ms": _NULLABLE_MS,
        "status": {"type": "string", "examples": ["completed"]}, "error_message": _NULLABLE_STRING,
        "created_at": _TIME}, required=("tool_name", "status", "created_at"))},
}), envelope=False)
_MCP_SUMMARY = _windowed("tools", _object({
    "server": {"type": "string", "examples": ["app"]}, "tool": {"type": "string", "examples": ["users_fetch"]},
    "call_count": _COUNT, "error_count": _COUNT,
    "confirmation_asked_count": {**_COUNT, "description": "Calls that sent a confirmation form."},
    "avg_duration_ms": _NULLABLE_MS, "p95_duration_ms": _NULLABLE_MS}))
_MCP_CALLS = _windowed("calls", _object({
    "server": {"type": "string"}, "tool": {"type": "string"}, "kind": _NULLABLE_STRING, "ref": _NULLABLE_STRING,
    "user_id": _NULLABLE_STRING, "status": {"type": "string", "description": "ok, error or asked."},
    "error_code": _NULLABLE_STRING, "confirmation": _NULLABLE_STRING, "duration_ms": _NULLABLE_MS,
    "client_id": {**_NULLABLE_STRING, "description": "The OAuth client the call came through; null for a JWT or an API key."},
    "created_at": _TIME}, required=("server", "tool", "status", "created_at")))
_AUDIT = _windowed("events", _object({
    "event_type": {"type": "string", "examples": ["auth.login.success"]}, "actor_id": _NULLABLE_STRING,
    "actor_email": _NULLABLE_STRING, "ip_address": _NULLABLE_STRING, "user_agent": _NULLABLE_STRING,
    "metadata": {"type": ["object", "null"]}, "created_at": _TIME}, required=("event_type", "created_at")))


def _check_bucket_count(window_seconds: int, bucket_seconds: Optional[int]) -> None:
    """Reject a window / bucket pair that would build more than MAX_TIMESERIES_BUCKETS
    buckets. bucket_seconds None (the default size) is always within the cap."""
    if bucket_seconds is None:
        return
    if math.ceil(window_seconds / bucket_seconds) <= MAX_TIMESERIES_BUCKETS:
        return
    raise RequestValidationError([{
        "type": "value_error",
        "loc": ("query", "bucket_seconds"),
        "msg": (
            f"window_seconds / bucket_seconds must be at most {MAX_TIMESERIES_BUCKETS} buckets; "
            f"raise bucket_seconds to at least {math.ceil(window_seconds / MAX_TIMESERIES_BUCKETS)}"
        ),
        "input": bucket_seconds,
    }])


def get_router(monitoring: "MonitoringModule") -> APIRouter:
    router = APIRouter(tags=["monitoring"])

    async def verify_ingestion_token(request: Request) -> None:
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            raise HTTPException(401, "Authorization header required")
        token = auth_header[len("Bearer "):]
        expected = monitoring.config.ingestion_key
        if not expected:
            raise HTTPException(503, "KIRAK_MONITORING_INGESTION_KEY not configured")
        # Bytes: compare_digest raises TypeError on a non-ASCII str (-> 500).
        if not hmac.compare_digest(token.encode(), expected.encode()):
            raise HTTPException(401, "Invalid monitoring token")

    def _require_storage():
        if monitoring._storage is None:
            if MONITORING_SINK_SQLITE not in monitoring.config.sinks:
                # 501, not 503: a setting, not an outage, so nothing should retry it.
                raise KirakException(
                    'monitoring.sinks has no "sqlite": records go to stdout only, so there is no '
                    "store to query",
                    code=NO_STORE, status_code=501,
                )
            raise HTTPException(503, "Monitoring storage not initialized (module not started)")
        return monitoring._storage

    @router.get("/ping", openapi_extra=_PING)
    async def ping() -> JSONResponse:
        return JSONResponse({"status": "ok"})

    @router.get("/health", openapi_extra=_HEALTH)
    async def health(_auth: None = Depends(verify_ingestion_token)) -> JSONResponse:
        storage = monitoring._storage
        # None, not False, when there is no SQLite sink: "unreachable" would be a false alarm.
        sqlite_reachable = None
        db_size_bytes = None
        if MONITORING_SINK_SQLITE in monitoring.config.sinks:
            sqlite_reachable = storage is not None and storage.is_current() and await storage.ping()
            db_size_bytes = storage.file_size_bytes() if storage is not None else 0

        return JSONResponse({
            "sinks": list(monitoring.config.sinks),
            "sqlite_reachable": sqlite_reachable,
            "request_queue_depth": monitoring._request_queue.qsize() if monitoring._request_queue else 0,
            "log_queue_depth": monitoring._log_queue.qsize() if monitoring._log_queue else 0,
            "request_dropped_count": monitoring.request_dropped_count,
            "log_dropped_count": monitoring.log_dropped_count,
            "ai_queue_depth": monitoring._ai_queue.qsize() if monitoring._ai_queue else 0,
            "ai_dropped_count": monitoring.ai_dropped_count,
            "mcp_queue_depth": monitoring._mcp_queue.qsize() if monitoring._mcp_queue else 0,
            "mcp_dropped_count": monitoring.mcp_dropped_count,
            "integration_queue_depth": monitoring._integration_queue.qsize() if monitoring._integration_queue else 0,
            "integration_dropped_count": monitoring.integration_dropped_count,
            "audit_queue_depth": monitoring._audit_queue.qsize() if monitoring._audit_queue else 0,
            "audit_dropped_count": monitoring.audit_dropped_count,
            # False once the background writer has ended: nothing queued is written anymore.
            "flush_running": monitoring._flush_task is not None and not monitoring._flush_task.done(),
            "db_size_bytes": db_size_bytes,
            "max_db_size_mb": monitoring.config.max_db_size_mb,
            "python_version": platform.python_version(),
        })

    @router.get("/metrics")
    async def metrics(_auth: None = Depends(verify_ingestion_token)) -> Response:
        storage = _require_storage()
        summary = await storage.get_summary(window_seconds=DEFAULT_SUMMARY_WINDOW_SECONDS)
        return Response(content=render_openmetrics(summary), media_type=OPENMETRICS_MEDIA_TYPE)

    @router.get("/summary", openapi_extra=_SUMMARY)
    async def summary(
        window_seconds: int = Query(DEFAULT_SUMMARY_WINDOW_SECONDS, ge=1),
        _auth: None = Depends(verify_ingestion_token),
    ) -> JSONResponse:
        storage = _require_storage()
        return JSONResponse(await storage.get_summary(window_seconds=window_seconds))

    @router.get("/trace/{request_id}", openapi_extra=_TRACE)
    async def trace(request_id: str, _auth: None = Depends(verify_ingestion_token)) -> JSONResponse:
        storage = _require_storage()
        return JSONResponse(await storage.get_trace(request_id))

    @router.post("/alerts/evaluate", openapi_extra=_ALERTS)
    async def alerts_evaluate(
        _auth: None = Depends(verify_ingestion_token),
        payload: Dict[str, Any] = Body(
            ...,
            examples=[{
                "checks": [
                    {"id": "rule_abc", "metric": "5xx_rate", "op": "gt", "value": 0.05,
                     "window_seconds": 300},
                    {"id": "rule_ghi", "metric": "health", "window_seconds": 60},
                ]
            }],
        ),
    ) -> JSONResponse:
        """Batch RED/health evaluation for Studio's alert poller (docs/Kirak
        Monitoring Alerts Design.md section 3.1) -- one call per poll cycle
        regardless of rule count."""
        storage = _require_storage()
        checks = payload.get("checks")
        if not isinstance(checks, list) or not checks:
            raise HTTPException(status_code=422, detail="'checks' must be a non-empty list")
        try:
            results = await evaluate_checks(storage, checks)
        except InvalidCheck as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
        return JSONResponse({"results": results})

    @router.get("/requests", openapi_extra=_ROUTES)
    async def requests(
        window_seconds: int = Query(DEFAULT_SUMMARY_WINDOW_SECONDS, ge=1),
        _auth: None = Depends(verify_ingestion_token),
    ) -> JSONResponse:
        storage = _require_storage()
        return JSONResponse(await storage.get_route_breakdown(window_seconds=window_seconds))

    @router.get("/requests/timeseries", openapi_extra=_TIMESERIES)
    async def requests_timeseries(
        window_seconds: int = Query(DEFAULT_SUMMARY_WINDOW_SECONDS, ge=1),
        bucket_seconds: Optional[int] = Query(None, ge=1),
        _auth: None = Depends(verify_ingestion_token),
    ) -> JSONResponse:
        _check_bucket_count(window_seconds, bucket_seconds)
        storage = _require_storage()
        return JSONResponse(await storage.get_timeseries(
            window_seconds=window_seconds, bucket_seconds=bucket_seconds,
        ))

    @router.get("/requests/latency-histogram", openapi_extra=_HISTOGRAM)
    async def latency_histogram(
        window_seconds: int = Query(DEFAULT_SUMMARY_WINDOW_SECONDS, ge=1),
        _auth: None = Depends(verify_ingestion_token),
    ) -> JSONResponse:
        storage = _require_storage()
        return JSONResponse(await storage.get_latency_histogram(window_seconds=window_seconds))

    @router.get("/requests/recent", openapi_extra=_RECENT_REQUESTS)
    async def recent_requests(
        window_seconds: int = Query(DEFAULT_SUMMARY_WINDOW_SECONDS, ge=1),
        limit: int = Query(DEFAULT_RECENT_REQUESTS_LIMIT, ge=1, le=200),
        status: Optional[Literal["2xx", "3xx", "4xx", "5xx"]] = Query(None),
        _auth: None = Depends(verify_ingestion_token),
    ) -> JSONResponse:
        storage = _require_storage()
        return JSONResponse(await storage.get_recent_requests(
            window_seconds=window_seconds, limit=limit, status_class=status,
        ))

    # ------------------------------------------------------------------ #
    # AI usage
    # ------------------------------------------------------------------ #

    @router.get("/ai/summary", openapi_extra=_AI_SUMMARY)
    async def ai_summary(
        window_seconds: int = Query(DEFAULT_SUMMARY_WINDOW_SECONDS, ge=1),
        _auth: None = Depends(verify_ingestion_token),
    ) -> JSONResponse:
        storage = _require_storage()
        return JSONResponse(await storage.get_ai_summary(window_seconds=window_seconds))

    @router.get("/ai/cost-timeseries", openapi_extra=_AI_COST)
    async def ai_cost_timeseries(
        window_seconds: int = Query(DEFAULT_SUMMARY_WINDOW_SECONDS, ge=1),
        bucket_seconds: Optional[int] = Query(None, ge=1),
        _auth: None = Depends(verify_ingestion_token),
    ) -> JSONResponse:
        _check_bucket_count(window_seconds, bucket_seconds)
        storage = _require_storage()
        return JSONResponse(await storage.get_ai_cost_timeseries(
            window_seconds=window_seconds, bucket_seconds=bucket_seconds,
        ))

    @router.get("/ai/agents", openapi_extra=_AI_AGENTS)
    async def ai_agents(
        window_seconds: int = Query(DEFAULT_SUMMARY_WINDOW_SECONDS, ge=1),
        _auth: None = Depends(verify_ingestion_token),
    ) -> JSONResponse:
        storage = _require_storage()
        return JSONResponse(await storage.get_ai_agent_breakdown(window_seconds=window_seconds))

    @router.get("/ai/models", openapi_extra=_AI_MODELS)
    async def ai_models(
        window_seconds: int = Query(DEFAULT_SUMMARY_WINDOW_SECONDS, ge=1),
        _auth: None = Depends(verify_ingestion_token),
    ) -> JSONResponse:
        storage = _require_storage()
        return JSONResponse(await storage.get_ai_model_breakdown(window_seconds=window_seconds))

    @router.get("/ai/tools", openapi_extra=_AI_TOOLS)
    async def ai_tools(
        window_seconds: int = Query(DEFAULT_SUMMARY_WINDOW_SECONDS, ge=1),
        _auth: None = Depends(verify_ingestion_token),
    ) -> JSONResponse:
        storage = _require_storage()
        return JSONResponse(await storage.get_ai_tool_breakdown(window_seconds=window_seconds))

    @router.get("/ai/runs", openapi_extra=_AI_RUNS)
    async def ai_runs(
        window_seconds: int = Query(DEFAULT_SUMMARY_WINDOW_SECONDS, ge=1),
        limit: int = Query(DEFAULT_RECENT_REQUESTS_LIMIT, ge=1, le=200),
        status: Optional[Literal["completed", "failed", "pending_approval"]] = Query(None),
        _auth: None = Depends(verify_ingestion_token),
    ) -> JSONResponse:
        storage = _require_storage()
        return JSONResponse(await storage.get_ai_recent_runs(
            window_seconds=window_seconds, limit=limit, status=status,
        ))

    @router.get("/mcp/summary", openapi_extra=_MCP_SUMMARY)
    async def mcp_summary(
        window_seconds: int = Query(DEFAULT_SUMMARY_WINDOW_SECONDS, ge=1),
        _auth: None = Depends(verify_ingestion_token),
    ) -> JSONResponse:
        storage = _require_storage()
        return JSONResponse(await storage.get_mcp_summary(window_seconds=window_seconds))

    @router.get("/mcp/calls", openapi_extra=_MCP_CALLS)
    async def mcp_calls(
        window_seconds: int = Query(DEFAULT_SUMMARY_WINDOW_SECONDS, ge=1),
        limit: int = Query(DEFAULT_RECENT_REQUESTS_LIMIT, ge=1, le=200),
        server: Optional[str] = Query(None),
        status: Optional[Literal["ok", "error", "asked"]] = Query(None),
        _auth: None = Depends(verify_ingestion_token),
    ) -> JSONResponse:
        storage = _require_storage()
        return JSONResponse(await storage.get_mcp_recent_calls(
            window_seconds=window_seconds, limit=limit, server=server, status=status,
        ))

    @router.get("/audit", openapi_extra=_AUDIT)
    async def audit(
        window_seconds: int = Query(DEFAULT_SUMMARY_WINDOW_SECONDS, ge=1),
        limit: int = Query(DEFAULT_RECENT_REQUESTS_LIMIT, ge=1, le=200),
        event_type: Optional[str] = Query(None, min_length=1),
        before: Optional[float] = Query(None),
        _auth: None = Depends(verify_ingestion_token),
    ) -> JSONResponse:
        storage = _require_storage()
        return JSONResponse(await storage.get_audit_events(
            window_seconds=window_seconds, limit=limit, event_type=event_type, before=before,
        ))

    @router.get("/ai/runs/{run_id}", openapi_extra=_AI_RUN_DETAIL)
    async def ai_run_detail(run_id: str, _auth: None = Depends(verify_ingestion_token)) -> JSONResponse:
        storage = _require_storage()
        return JSONResponse(await storage.get_ai_run_detail(run_id))

    return router

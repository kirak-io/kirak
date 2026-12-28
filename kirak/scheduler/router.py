# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Scheduler REST API router.

Endpoints are admin/system only and useful for:
- Programmatic job submission from external services
- Inspecting and cancelling pending jobs
- Managing DB-defined cron schedules (scheduler_jobs rows with cron_expression
  set -- see docs/modules/scheduler.md, "Dynamic Schedules")
"""

import hmac
import json
import os
import time
from collections import deque
from typing import TYPE_CHECKING, Any, Dict, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from kirak.auth.operations.get_current_user import require_access, resolve_caller
from kirak.core import access_levels
from kirak.core.manifest import SCHEDULER_MODE_TICK
from kirak.core.error_response import create_success_response
from kirak.core.route_operation import route_answer

if TYPE_CHECKING:
    from .scheduler import SchedulerModule

_SCHEDULE_STATUSES = ("scheduled", "paused")

# What the routes answer with (route_answer). Jobs and schedules are scheduler_jobs rows: a schedule is
# a row with cron_expression set.
_NULLABLE_INTEGER = ["integer", "null"]
_NULLABLE_STRING = ["string", "null"]
_TIME = {"type": _NULLABLE_STRING, "examples": ["2026-08-27T10:11:12"]}
_UNIX_TIME = {"type": "integer", "description": "Unix time.", "examples": [1788000000]}
_JOB_ID = {"type": "string", "description": "The job's id at its provider.", "examples": ["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0080"]}
_ROW = {
    "id": {"type": "string", "format": "uuid", "examples": ["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0080"]},
    "queue": {"type": "string", "examples": ["default"]},
    "task": {"type": "string", "examples": ["send_welcome_email"]},
    "payload": {"type": ["object", "null"], "examples": [{"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"}]},
    "run_at": _UNIX_TIME,
    "status": {"type": "string", "description": "pending, running, done or failed; scheduled or paused for "
               "a schedule.", "examples": ["pending"]},
    "priority": {"type": "integer", "examples": [0]},
    "attempts": {"type": "integer", "examples": [0]},
    "max_attempts": {"type": "integer", "examples": [3]},
    "error": {"type": _NULLABLE_STRING, "examples": [None]},
    "started_at": {**_TIME, "examples": [None]},
    "completed_at": {**_TIME, "examples": [None]},
    "lease_until": {"type": _NULLABLE_INTEGER},
    "cron_expression": {"type": _NULLABLE_STRING},
    "last_run": {"type": _NULLABLE_INTEGER},
    "schedule_id": {"type": _NULLABLE_STRING, "format": "uuid", "description": "The schedule that started this run."},
    "created_at": _TIME,
}
_JOB = {"type": "object", "required": ["id", "task", "status"], "properties": _ROW}
_SCHEDULE = {"type": "object", "required": ["id", "cron_expression", "status"], "properties": {
    **_ROW,
    "task": {"type": "string", "examples": ["api_call"]},
    "status": {"type": "string", "enum": list(_SCHEDULE_STATUSES)},
    "cron_expression": {"type": "string", "examples": ["0 9 * * 1"]},
    "payload": {"type": "object", "description": "The call it makes.", "examples": [{
        "name": "weekly-digest", "method": "POST", "path": "/hooks/send-weekly-digest", "headers": {},
        "body": {}}]},
    "next_run_at": {"type": _NULLABLE_INTEGER, "description": "Unix time of the next run; null when paused.",
                    "examples": [1788339600]},
}}
_ENQUEUED = {"type": "object", "required": ["job_id", "provider", "run_at"], "properties": {
    "job_id": _JOB_ID,
    "provider": {"type": "string", "description": "The provider instance that holds it.", "examples": ["db"]},
    "run_at": _UNIX_TIME,
}}
_REGISTERED = {"type": "object", "required": ["tasks", "crons", "providers", "default_provider"], "properties": {
    "tasks": {"type": "array", "items": {"type": "string"}, "examples": [["send_welcome_email"]]},
    "crons": {"type": "object", "additionalProperties": {"type": "string"},
              "description": "Each cron job's expression by its name.", "examples": [{"nightly_cleanup": "0 3 * * *"}]},
    "providers": {"type": "array", "items": {"type": "string"}, "examples": [["db"]]},
    "default_provider": {"type": _NULLABLE_STRING, "description": "Null when no provider is set up.",
                         "examples": ["db"]},
}}


def get_router(scheduler: "SchedulerModule") -> APIRouter:
    from .scheduler import SCHEDULE_SIGNATURE_KEY, sign_schedule, verified_schedule_payload

    router = APIRouter(tags=["scheduler"])

    async def _admin_or_system(request: Request) -> None:
        """401 without a credential, 403 unless the caller is an admin (or Kirak's own code)."""
        require_access(access_levels.ADMIN, await resolve_caller(scheduler._auth, request))

    async def _next_due_headers() -> Dict[str, str]:
        """Hint for a writer, in tick mode only: when the scheduler next has work due. The same
        value goes to the host's next-due webhook when one is set."""
        if scheduler.config.mode != SCHEDULER_MODE_TICK:
            return {}
        next_due = await scheduler.next_due()
        await scheduler.notify_next_due(next_due)
        return {} if next_due is None else {NEXT_DUE_HEADER: str(next_due)}

    def _require_database_backend() -> None:
        if scheduler._database_backend() is None:
            raise HTTPException(
                status_code=400,
                detail="This operation requires a scheduler provider of type 'database'",
            )
        if scheduler._kirak_instance is None:
            raise HTTPException(status_code=503, detail="Kirak instance not available")

    def _next_run_at(row: Dict[str, Any]) -> Optional[int]:
        """Recomputed live from (cron_expression, now) on every read -- never
        precomputed/stored, same principle as is_due() in cron.py. None for
        a paused schedule (nothing to run) or a malformed expression."""
        if row.get("status") != "scheduled":
            return None
        from .cron import next_run
        try:
            return next_run(row["cron_expression"], int(time.time()))
        except ValueError:
            return None

    def _raw_payload(row: Dict[str, Any]) -> Dict[str, Any]:
        payload = row.get("payload") or {}
        if isinstance(payload, str):
            try:
                payload = json.loads(payload) if payload else {}
            except ValueError:
                payload = {}
        return payload

    def _decode_payload(row: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(row)
        out["payload"] = {k: v for k, v in _raw_payload(row).items() if k != SCHEDULE_SIGNATURE_KEY}
        if row.get("cron_expression"):
            out["next_run_at"] = _next_run_at(row)
        return out

    def _validate_cron_expression(expr: str) -> str:
        expr = (expr or "").strip()
        if not expr:
            raise HTTPException(status_code=422, detail="'cron_expression' is required")
        from .cron import check_min_interval, validate_expression
        try:
            validate_expression(expr)
            if scheduler.config.mode == SCHEDULER_MODE_TICK:
                check_min_interval(expr, scheduler.config.min_interval_seconds, int(time.time()))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"Invalid cron_expression: {exc}")
        return expr

    @router.post("/enqueue", openapi_extra=route_answer(_ENQUEUED))
    async def enqueue_job(
        _auth: None = Depends(_admin_or_system),
        payload: Dict[str, Any] = Body(
            ...,
            example={
                "task": "send_welcome_email",
                "payload": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"},
                "queue": "default",
                "priority": 0,
                "provider": "db",
            },
        )
    ) -> JSONResponse:
        """Enqueue a background job. Task must be registered in the application.

        "provider" (optional) names the backend instance; omitted means the default provider."""
        task = payload.get("task")
        if not task:
            raise HTTPException(status_code=422, detail="'task' field is required")

        job_payload = payload.get("payload", {})
        queue = payload.get("queue", scheduler.config.default_queue)
        priority = int(payload.get("priority", 0))
        run_after = int(payload.get("run_after", 0))  # delay in seconds
        run_at = int(time.time()) + run_after

        result = await scheduler.enqueue({
            "task": task,
            "payload": job_payload,
            "queue": queue,
            "priority": priority,
            "run_at": run_at,
            "provider": payload.get("provider"),
            "_announce": False,
        })
        return JSONResponse(create_success_response(data={
            "job_id": result["data"]["job_id"], "provider": result["data"]["provider"],
            "run_at": result["data"]["run_at"],
        }), headers=await _next_due_headers())

    @router.get("/jobs", openapi_extra=route_answer({"type": "array", "items": _JOB}))
    async def list_jobs(
        _auth: None = Depends(_admin_or_system),
        status: Optional[str] = Query(None, description="Filter by status: pending|running|done|failed"),
        queue: Optional[str] = Query(None, description="Filter by queue name"),
        schedule_id: Optional[str] = Query(None, description="Filter to runs spawned by one DB-defined schedule"),
        limit: int = Query(50, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ) -> JSONResponse:
        """List execution rows from scheduler_jobs. Only available with the database backend.

        Excludes DB-defined schedule (definition) rows -- those are a
        different kind of row in the same table, listed via /schedules
        instead.
        """
        _require_database_backend()

        where: Dict[str, Any] = {"cron_expression__is_null": 1}
        if status:
            where["status"] = status
        if queue:
            where["queue"] = queue
        if schedule_id is not None:
            where["schedule_id"] = schedule_id

        result = await scheduler._kirak_instance.fetch(
            "scheduler_jobs", where, order_by="created_at", order="DESC", limit=limit, offset=offset)
        return JSONResponse(create_success_response(data=result.get("data") or []))

    @router.get("/jobs/{job_id}", openapi_extra=route_answer(_JOB))
    async def get_job(job_id: str, _auth: None = Depends(_admin_or_system)) -> JSONResponse:
        """Get a single job by ID. Only available with the database backend."""
        _require_database_backend()

        result = await scheduler._kirak_instance.fetch("scheduler_jobs", {"id": job_id}, limit=1)
        rows = result.get("data") or []
        if not rows:
            raise HTTPException(status_code=404, detail=f"Job {job_id} not found")
        return JSONResponse(create_success_response(data=rows[0]))

    @router.delete("/jobs/{job_id}", openapi_extra=route_answer({"type": "object", "required": ["job_id"], "properties": {"job_id": {"type": "string", "format": "uuid", "examples": ["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0080"]}}}))
    async def cancel_job(job_id: str, _auth: None = Depends(_admin_or_system)) -> JSONResponse:
        """Cancel a pending job (only works if status is still 'pending')."""
        _require_database_backend()

        update_result = await scheduler._kirak_instance.update("scheduler_jobs", {
            "id": job_id,
            "status": "pending",
        }, {
            "status": "failed",
            "error": "Cancelled by user",
        })
        data = (update_result.get("data") or {}) if update_result else {}
        affected = data.get("updated_count", 0)
        if affected == 0:
            raise HTTPException(
                status_code=409,
                detail=f"Job {job_id} is not pending (may already be running or completed)"
            )
        return JSONResponse(create_success_response(
            data={"job_id": job_id}, message=f"Job {job_id} cancelled",
        ))

    @router.get("/registered", openapi_extra=route_answer(_REGISTERED))
    async def list_registered(_auth: None = Depends(_admin_or_system)) -> JSONResponse:
        """List all registered tasks, cron jobs and scheduler providers in this worker."""
        tasks = list(scheduler._registry.keys())
        crons = {
            name: expr for name, (expr, _) in scheduler._cron_registry.items()
        }
        return JSONResponse(create_success_response(data={
            "tasks": tasks, "crons": crons,
            "providers": scheduler._providers.names, "default_provider": scheduler._providers.default,
        }))

    # ------------------------------------------------------------------ #
    # DB-defined schedules (scheduler_jobs rows with cron_expression set)
    # ------------------------------------------------------------------ #

    @router.get("/schedules", openapi_extra=route_answer({"type": "array", "items": _SCHEDULE}))
    async def list_schedules(
        _auth: None = Depends(_admin_or_system),
        limit: int = Query(50, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ) -> JSONResponse:
        _require_database_backend()

        result = await scheduler._kirak_instance.fetch(
            "scheduler_jobs", {"cron_expression__is_not_null": 1},
            order_by="created_at", order="DESC", limit=limit, offset=offset)
        rows = [_decode_payload(r) for r in (result.get("data") or [])]
        return JSONResponse(create_success_response(data=rows))

    @router.post("/schedules", openapi_extra=route_answer(_SCHEDULE))
    async def create_schedule(
        _auth: None = Depends(_admin_or_system),
        body: Dict[str, Any] = Body(
            ...,
            example={
                "name": "weekly-digest",
                "cron_expression": "0 9 * * 1",
                "queue": "default",
                "method": "POST",
                "path": "/hooks/send-weekly-digest",
                "headers": {},
                "body": {},
            },
        ),
    ) -> JSONResponse:
        _require_database_backend()

        cron_expression = _validate_cron_expression(body.get("cron_expression"))
        path = (body.get("path") or "").strip()
        if not path:
            raise HTTPException(status_code=422, detail="'path' is required")
        queue = (body.get("queue") or scheduler.config.default_queue)
        _refuse_credential_headers(body.get("headers"))

        data = {
            "queue": queue,
            "task": "api_call",
            "payload": sign_schedule(cron_expression, queue, {
                "name": (body.get("name") or "").strip() or None,
                "method": (body.get("method") or "GET").upper(),
                "path": path,
                "headers": body.get("headers") or {},
                "body": body.get("body"),
            }),
            "run_at": int(time.time()),
            "status": "scheduled",
            "cron_expression": cron_expression,
            # From 0, is_due() is true for almost any expression: the schedule
            # would fire on the next tick instead of at its first matching time.
            "last_run": int(time.time()),
        }
        created = await scheduler._kirak_instance.create("scheduler_jobs", data)
        # create returns only the new id; read the row back like update_schedule does.
        result = await scheduler._kirak_instance.fetch(
            "scheduler_jobs", {"id": created["data"]["id"]}, limit=1,
        )
        return JSONResponse(create_success_response(data=_decode_payload(result["data"][0])),
                            headers=await _next_due_headers())

    @router.get("/schedules/{schedule_id}", openapi_extra=route_answer(_SCHEDULE))
    async def get_schedule(schedule_id: str, _auth: None = Depends(_admin_or_system)) -> JSONResponse:
        _require_database_backend()

        result = await scheduler._kirak_instance.fetch("scheduler_jobs", {
            "id": schedule_id,
            "cron_expression__is_not_null": 1,
        }, limit=1)
        rows = result.get("data") or []
        if not rows:
            raise HTTPException(status_code=404, detail=f"Schedule {schedule_id} not found")
        return JSONResponse(create_success_response(data=_decode_payload(rows[0])))

    @router.post("/schedules/{schedule_id}/run", openapi_extra=route_answer({"type": "object", "required": ["job_id", "run_at"], "properties": {"job_id": _JOB_ID, "run_at": _UNIX_TIME}}))
    async def run_schedule(schedule_id: str, _auth: None = Depends(_admin_or_system)) -> JSONResponse:
        """Manually trigger one execution of a schedule right now, tagging
        the resulting job row with schedule_id -- the same attribution
        _check_db_schedules() gives an automatic firing, so a manual run
        shows up correctly in that schedule's history instead of looking
        unrelated to it."""
        _require_database_backend()

        existing = await scheduler._kirak_instance.fetch("scheduler_jobs", {
            "id": schedule_id,
            "cron_expression__is_not_null": 1,
        }, limit=1)
        rows = existing.get("data") or []
        if not rows:
            raise HTTPException(status_code=404, detail=f"Schedule {schedule_id} not found")

        payload = verified_schedule_payload(rows[0].get("cron_expression"), rows[0].get("queue"), _raw_payload(rows[0]))
        if payload is None:
            raise HTTPException(status_code=409, detail=f"Schedule {schedule_id} failed its signature check and cannot run")
        queue = rows[0].get("queue") or scheduler.config.default_queue
        run_at = int(time.time())
        # Always the database provider: the job row id links this run to its schedule.
        result = await scheduler.enqueue({
            "task": "api_call", "payload": payload, "queue": queue,
            "run_at": run_at, "provider": scheduler._database_provider_name(),
            "_skip_registry_check": True, "_announce": False,
        })
        job_id = result["data"]["job_id"]
        await scheduler._kirak_instance.update("scheduler_jobs", {"id": job_id}, {"schedule_id": schedule_id})
        return JSONResponse(create_success_response(data={"job_id": job_id, "run_at": run_at}),
                            headers=await _next_due_headers())

    @router.put("/schedules/{schedule_id}", openapi_extra=route_answer(_SCHEDULE))
    async def update_schedule(
        schedule_id: str,
        _auth: None = Depends(_admin_or_system),
        body: Dict[str, Any] = Body(...),
    ) -> JSONResponse:
        _require_database_backend()

        existing = await scheduler._kirak_instance.fetch("scheduler_jobs", {
            "id": schedule_id,
            "cron_expression__is_not_null": 1,
        }, limit=1)
        rows = existing.get("data") or []
        if not rows:
            raise HTTPException(status_code=404, detail=f"Schedule {schedule_id} not found")

        data: Dict[str, Any] = {}

        if "cron_expression" in body:
            data["cron_expression"] = _validate_cron_expression(body.get("cron_expression"))

        if "status" in body:
            status = body.get("status")
            if status not in _SCHEDULE_STATUSES:
                raise HTTPException(
                    status_code=422,
                    detail=f"'status' must be one of {_SCHEDULE_STATUSES}",
                )
            data["status"] = status

        if "queue" in body:
            data["queue"] = body.get("queue") or scheduler.config.default_queue

        if any(k in body for k in ("name", "method", "path", "headers", "body")):
            current_payload = _decode_payload(rows[0])["payload"]
            if "name" in body:
                current_payload["name"] = (body.get("name") or "").strip() or None
            if "method" in body:
                current_payload["method"] = (body.get("method") or "GET").upper()
            if "path" in body:
                path = (body.get("path") or "").strip()
                if not path:
                    raise HTTPException(status_code=422, detail="'path' cannot be empty")
                current_payload["path"] = path
            if "headers" in body:
                _refuse_credential_headers(body.get("headers"))
                current_payload["headers"] = body.get("headers") or {}
            if "body" in body:
                current_payload["body"] = body.get("body")
            data["payload"] = current_payload

        if any(k in data for k in ("cron_expression", "queue", "payload")):
            cron = data.get("cron_expression", rows[0].get("cron_expression"))
            queue_value = data.get("queue", rows[0].get("queue"))
            payload = data.get("payload") or _decode_payload(rows[0])["payload"]
            data["payload"] = sign_schedule(cron, queue_value, payload)

        if not data:
            raise HTTPException(status_code=422, detail="No recognized fields to update")

        await scheduler._kirak_instance.update("scheduler_jobs", {"id": schedule_id}, data)
        result = await scheduler._kirak_instance.fetch("scheduler_jobs", {"id": schedule_id}, limit=1)
        row = (result.get("data") or [None])[0]
        return JSONResponse(create_success_response(data=_decode_payload(row) if row else None),
                            headers=await _next_due_headers())

    @router.delete("/schedules/{schedule_id}", openapi_extra=route_answer({"type": "object", "required": ["id"], "properties": {"id": {"type": "string", "format": "uuid", "examples": ["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007"]}}}))
    async def delete_schedule(schedule_id: str, _auth: None = Depends(_admin_or_system)) -> JSONResponse:
        """Delete a schedule definition. Its past execution rows (schedule_id
        pointing at it) are left untouched."""
        _require_database_backend()

        existing = await scheduler._kirak_instance.fetch("scheduler_jobs", {
            "id": schedule_id,
            "cron_expression__is_not_null": 1,
        }, limit=1)
        if not existing.get("data"):
            raise HTTPException(status_code=404, detail=f"Schedule {schedule_id} not found")

        await scheduler._kirak_instance.destroy("scheduler_jobs", {"id": schedule_id})
        return JSONResponse(create_success_response(
            data={"id": schedule_id}, message=f"Schedule {schedule_id} deleted",
        ))

    return router


# A schedule is stored in plain text and re-sent on every firing, so it may not carry credentials
CREDENTIAL_HEADERS = frozenset({
    "authorization", "proxy-authorization", "cookie", "x-api-key", "x-kirak-tick-token",
})


def _refuse_credential_headers(headers: Any) -> None:
    if not isinstance(headers, dict):
        return
    for name in headers:
        if str(name).lower() in CREDENTIAL_HEADERS:
            raise HTTPException(
                status_code=422,
                detail=f"header '{name}' is a credential and cannot be stored in a schedule",
            )

# Tick mode: Studio calls this route on a schedule. The token is per tenant.
TICK_PATH = "/_kirak/scheduler/tick"
NEXT_DUE_HEADER = "X-Kirak-Next-Due"
TICK_TOKEN_HEADER = "x-kirak-tick-token"
# A job starts only if its whole job_timeout (at most 20 s) fits the budget left, so the default
# budget must be above that ceiling
TICK_DEFAULT_BUDGET_S = 25.0
# Below the 30 s request timeout of a paid tenant, so a tick finishes inside its request
TICK_MAX_BUDGET_S = 25.0
TICK_MIN_BUDGET_S = 0.1
# Per process. Valid-token ticks and wrong-token guesses each have their own window of this size
TICK_RATE_LIMIT = 6
TICK_RATE_WINDOW_S = 60.0


class _RateWindow:
    def __init__(self, limit: int, window_s: float) -> None:
        self._limit = limit
        self._window_s = window_s
        self._times: deque = deque()

    def allow(self, now: float) -> bool:
        while self._times and now - self._times[0] >= self._window_s:
            self._times.popleft()
        if len(self._times) >= self._limit:
            return False
        self._times.append(now)
        return True


def get_tick_router(scheduler: "SchedulerModule") -> APIRouter:
    """The tick route. Mounted only in tick mode, and only when the token is configured: without
    KIRAK_SCHEDULER_TICK_TOKEN the route answers 404, as if it did not exist."""
    router = APIRouter(tags=["scheduler"])
    # Valid and wrong tokens have separate windows: a flood of guesses must not use up the
    # window a real tick needs
    window = _RateWindow(TICK_RATE_LIMIT, TICK_RATE_WINDOW_S)
    guess_window = _RateWindow(TICK_RATE_LIMIT, TICK_RATE_WINDOW_S)

    @router.post(TICK_PATH, openapi_extra=route_answer({
        "type": "object", "required": ["ok", "next_due"],
        "properties": {"ok": {"type": "boolean", "enum": [True]},
                       "next_due": {"type": ["integer", "null"], "description": "Unix time work is next due; "
                                    "null when nothing is waiting.", "examples": [1788000300]}},
    }, envelope=False))
    async def tick(request: Request, budget_s: float = Query(TICK_DEFAULT_BUDGET_S)) -> Dict[str, Any]:
        expected = os.getenv("KIRAK_SCHEDULER_TICK_TOKEN", "")
        if not expected:
            raise HTTPException(status_code=404, detail="Not Found")
        supplied = request.headers.get(TICK_TOKEN_HEADER, "")
        now = time.monotonic()
        if not hmac.compare_digest(supplied.encode(), expected.encode()):
            if not guess_window.allow(now):
                raise HTTPException(status_code=429, detail="Too many tick requests")
            raise HTTPException(status_code=401, detail="Invalid tick token")
        if not window.allow(now):
            raise HTTPException(status_code=429, detail="Too many tick requests")

        budget = min(max(budget_s, TICK_MIN_BUDGET_S), TICK_MAX_BUDGET_S)
        next_due = await scheduler.run_once(budget)
        return {"ok": True, "next_due": next_due}

    return router

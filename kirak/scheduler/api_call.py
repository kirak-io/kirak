# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Built-in scheduler task: api_call.

The only way a DB-defined cron schedule (a scheduler_jobs row with
cron_expression set -- see docs/modules/scheduler.md, "Dynamic Schedules")
can "do something" is call one of this same app's own HTTP
endpoints -- never arbitrary code, never an external URL. Dispatch goes
through httpx.ASGITransport bound directly to this app's own FastAPI
instance: there is no socket and no DNS lookup, so no string stored as
`path` can ever reach a real network host other than this same in-process
app, regardless of what it looks like (even a full "http://..." URL would
still be routed into this app's own ASGI router, not out to the network).

Registered directly into the scheduler's task registry (not through the
public @kirak.scheduler.task decorator, which is meant for project code)
so it exists on every app with the scheduler module enabled, independent
of anything a project's own on_kirak_ready registers.
"""
import logging
from typing import TYPE_CHECKING, Any, Dict

import httpx

if TYPE_CHECKING:
    from .scheduler import SchedulerModule

TASK_NAME = "api_call"

logger = logging.getLogger("scheduler.api_call")


async def _api_call(scheduler: "SchedulerModule", payload: Dict[str, Any]) -> None:
    app = getattr(scheduler._kirak_instance, "app", None)
    if app is None:
        raise RuntimeError("api_call: no FastAPI app available on this Kirak instance")

    method = (payload.get("method") or "GET").upper()
    path = payload.get("path") or "/"
    if not path.startswith("/"):
        path = "/" + path
    headers = payload.get("headers") or {}
    body = payload.get("body")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://internal") as client:
        response = await client.request(method, path, headers=headers, json=body)

    if response.status_code >= 400:
        raise RuntimeError(
            f"api_call {method} {path} failed: HTTP {response.status_code} "
            f"{response.text[:300]}"
        )
    logger.debug("api_call %s %s -> %d", method, path, response.status_code)


def register(scheduler: "SchedulerModule") -> None:
    """Register the api_call task on this scheduler instance."""
    async def _task(payload: Dict[str, Any]) -> None:
        await _api_call(scheduler, payload)

    scheduler.task(TASK_NAME)(_task)

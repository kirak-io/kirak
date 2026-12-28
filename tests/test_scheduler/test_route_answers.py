# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The scheduler routes on a real SQLite database: each 200 answer matches the answer the route
declares (route_answer), checked by the conftest. Only the queue the jobs go to is a stand-in."""
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI

from kirak.core.builtin_models import load_builtin_models
from kirak.core.context import as_system
from kirak.core.providers import ProviderSet
from kirak.scheduler.scheduler import SchedulerModule
from tests.db_engines import sqlite_engine

_ADMIN = {"role": "admin", "token": None, "status_code": 200}


@pytest.fixture
async def client(tmp_path):
    models = load_builtin_models(["scheduler"], {})
    engine = await sqlite_engine(tmp_path / "scheduler.db", {"scheduler_jobs": models["scheduler_jobs"]})
    scheduler = SchedulerModule(db_pool=None)
    scheduler._providers = ProviderSet(scheduler._backend_registry, "db", {"db": {"type": "database"}})
    scheduler._backends = {"db": AsyncMock(enqueue=AsyncMock(return_value="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0029"))}
    scheduler._kirak_instance = engine
    scheduler.task("send_welcome_email")(AsyncMock())
    app = FastAPI()
    app.include_router(scheduler.router(), prefix="/scheduler")
    with as_system():
        await engine.create("scheduler_jobs", {"task": "send_welcome_email", "payload": {"user_id": 1},
                                               "run_at": 1788000000})
    with patch("kirak.auth.operations.get_current_user.get_auth_dependency",
               return_value=AsyncMock(return_value=_ADMIN)):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            yield http
    await engine.db.disconnect()


async def test_every_scheduler_route_answers_as_declared(client):
    with as_system():
        job = (await client.get("/scheduler/jobs")).json()["data"][0]["id"]
        created = await client.post("/scheduler/schedules", json={
            "name": "weekly-digest", "cron_expression": "0 9 * * 1", "method": "POST",
            "path": "/hooks/send-weekly-digest"})
        schedule = created.json()["data"]["id"]
        calls = [
            ("POST", "/enqueue", {"json": {"task": "send_welcome_email", "payload": {"user_id": 2}}}),
            ("GET", "/jobs", {}),
            ("GET", f"/jobs/{job}", {}),
            ("DELETE", f"/jobs/{job}", {}),
            ("GET", "/registered", {}),
            ("GET", "/schedules", {}),
            ("GET", f"/schedules/{schedule}", {}),
            ("PUT", f"/schedules/{schedule}", {"json": {"status": "paused"}}),
            ("POST", f"/schedules/{schedule}/run", {}),
            ("DELETE", f"/schedules/{schedule}", {}),
        ]
        statuses = [(m, p, (await client.request(m, f"/scheduler{p}", **kw)).status_code) for m, p, kw in calls]
    assert created.status_code == 200
    assert [s for s in statuses if s[2] != 200] == []

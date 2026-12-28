# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""/scheduler/schedules and /scheduler/jobs against a real database.

The unit tests mock the Kirak instance, so they cannot tell a soft delete
from a hard one or catch a column the migration does not create. Here the
router runs on a real CrudEngine over the scheduler_jobs table that
`kirak db migrate` would create.

Requires ``KIRAK_INTEGRATION=1`` and live MySQL + Postgres
(``tests/docker-compose.yml``). The whole module is skipped otherwise.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from kirak.cli.ddl import generate_create_table
from kirak.core.context import set_user_context
from kirak.core.providers import ProviderSet
from kirak.scheduler.scheduler import SchedulerModule
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

_MODELS = json.loads(
    (Path(__file__).parents[2] / "kirak" / "scheduler" / "scheduler_models.json").read_text()
)
_SYSTEM = {"role": "system", "token": None, "user_id": None}


async def _execute(db, statements):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            for stmt in statements:
                await cur.execute(stmt)


@pytest_asyncio.fixture(params=ENGINES)
async def api(request, tmp_path_factory):
    """Yield (client, engine) for a scheduler router on a fresh scheduler_jobs table."""
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine

    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory))
    await db.connect()
    create = generate_create_table("scheduler_jobs", _MODELS["scheduler_jobs"], request.param)
    await _execute(db, ["DROP TABLE IF EXISTS scheduler_jobs", *create.split(";\n")])

    engine = CrudEngine(models=_MODELS, db_pool=db, auth=None)
    scheduler = SchedulerModule(db_pool=None)
    scheduler._providers = ProviderSet(scheduler._backend_registry, "db", {"db": {"type": "database"}})
    scheduler._backends = {"db": AsyncMock()}
    # Only the CRUD methods: CrudEngine.manifest is None, which SchedulerModule.config
    # would read as "a manifest was given" instead of falling back to the defaults.
    scheduler._kirak_instance = SimpleNamespace(
        fetch=engine.fetch, create=engine.create, update=engine.update,
        delete=engine.delete, destroy=engine.destroy,
    )
    app = FastAPI()
    app.include_router(scheduler.router())

    admin = AsyncMock(return_value={"role": "admin", "token": None, "status_code": 200})
    transport = httpx.ASGITransport(app=app)
    try:
        with patch("kirak.auth.operations.get_current_user.get_auth_dependency", return_value=admin):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                yield client, engine
    finally:
        await _execute(db, ["DROP TABLE IF EXISTS scheduler_jobs"])
        await db.disconnect()


async def _create_schedule(client) -> dict:
    response = await client.post("/schedules", json={
        "name": "nightly", "cron_expression": "0 3 * * *", "method": "POST", "path": "/reports",
    })
    assert response.status_code == 200, response.text
    return response.json()["data"]


@pytest.mark.asyncio
async def test_soft_delete_is_refused_on_scheduler_jobs(api):
    """Why DELETE /schedules/{id} must hard-delete: the model has no soft delete."""
    client, engine = api
    created = await _create_schedule(client)
    set_user_context(_SYSTEM)
    with pytest.raises(Exception, match="(?i)soft delete"):
        await engine.delete("scheduler_jobs", {"id": created["id"]})


@pytest.mark.asyncio
async def test_schedule_lifecycle(api):
    client, _ = api
    before = int(time.time())
    created = await _create_schedule(client)
    assert created["status"] == "scheduled"
    assert created["payload"]["path"] == "/reports"
    assert before <= created["last_run"] <= int(time.time())
    assert created["next_run_at"] > before
    schedule_id = created["id"]

    body = (await client.get("/schedules")).json()
    assert body["status"] == "success"
    assert [row["id"] for row in body["data"]] == [schedule_id]

    response = await client.put(f"/schedules/{schedule_id}", json={"status": "paused"})
    assert response.status_code == 200, response.text
    assert response.json()["data"]["status"] == "paused"
    assert response.json()["data"]["next_run_at"] is None

    response = await client.delete(f"/schedules/{schedule_id}")
    assert response.status_code == 200, response.text
    assert response.json()["data"] == {"id": schedule_id}
    assert (await client.get(f"/schedules/{schedule_id}")).status_code == 404
    assert (await client.get("/schedules")).json()["data"] == []


@pytest.mark.asyncio
async def test_invalid_cron_is_not_stored(api):
    client, _ = api
    for expr in ("99 99 * * *", "0 0 31 2 *"):
        response = await client.post("/schedules", json={"cron_expression": expr, "path": "/x"})
        assert response.status_code == 422, expr
    assert (await client.get("/schedules")).json()["data"] == []


@pytest.mark.asyncio
async def test_jobs_list_and_cancel(api):
    client, engine = api
    await _create_schedule(client)  # must not show up in /jobs
    set_user_context(_SYSTEM)
    created = await engine.create("scheduler_jobs", {
        "queue": "default",
        "task": "t",
        "payload": {},
        "run_at": int(time.time()),
    })
    job_id = created["data"]["id"]

    body = (await client.get("/jobs")).json()
    assert body["status"] == "success"
    assert [row["id"] for row in body["data"]] == [job_id]

    response = await client.delete(f"/jobs/{job_id}")
    assert response.status_code == 200, response.text
    assert response.json()["data"] == {"job_id": job_id}
    assert (await client.get(f"/jobs/{job_id}")).json()["data"]["status"] == "failed"
    assert (await client.delete(f"/jobs/{job_id}")).status_code == 409

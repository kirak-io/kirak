# SPDX-License-Identifier: Apache-2.0
"""Against a real database: the daily cleanup deletes only finished job rows older
than job_retention_days, and keeps schedule definitions and unfinished jobs.

Requires ``KIRAK_INTEGRATION=1`` and live MySQL + Postgres (``tests/docker-compose.yml``); SQLite is a temporary file.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

from kirak.cli.ddl import generate_create_table
from kirak.core.context import as_system
from kirak.core.providers import ProviderSet
from kirak.scheduler.scheduler import SchedulerModule
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

_MODELS = json.loads(
    (Path(__file__).parents[2] / "kirak" / "scheduler" / "scheduler_models.json").read_text()
)


async def _execute(db, statements):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            for stmt in statements:
                await cur.execute(stmt)


@pytest_asyncio.fixture(params=ENGINES)
async def scheduler(request, tmp_path_factory):
    """A SchedulerModule (default 7-day retention) on a fresh scheduler_jobs table."""
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine

    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory))
    await db.connect()
    create = generate_create_table("scheduler_jobs", _MODELS["scheduler_jobs"], request.param)
    await _execute(db, ["DROP TABLE IF EXISTS scheduler_jobs", *create.split(";\n")])

    engine = CrudEngine(models=_MODELS, db_pool=db, auth=None)
    s = SchedulerModule(db_pool=None)
    s._providers = ProviderSet(s._backend_registry, "db", {"db": {"type": "database"}})
    s._kirak_instance = SimpleNamespace(fetch=engine.fetch, create=engine.create, destroy=engine.destroy)
    try:
        yield s
    finally:
        await _execute(db, ["DROP TABLE IF EXISTS scheduler_jobs"])
        await db.disconnect()


def _days_ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


_ROWS = {
    "old done": {"status": "done", "completed_at": _days_ago(8)},
    "old failed": {"status": "failed", "completed_at": _days_ago(30)},
    "recent done": {"status": "done", "completed_at": _days_ago(6)},
    "old pending": {"status": "pending"},
    "old running": {"status": "running"},
    "schedule definition": {"status": "scheduled", "cron_expression": "0 3 * * *", "completed_at": _days_ago(30)},
}


@pytest.mark.asyncio
async def test_cleanup_deletes_only_old_finished_jobs(scheduler):
    kirak = scheduler._kirak_instance
    with as_system():
        for name, row in _ROWS.items():
            await kirak.create("scheduler_jobs", {"task": name, "run_at": 0, **row})

    await scheduler._prune_job_history({})

    with as_system():
        left = await kirak.fetch("scheduler_jobs", limit=50)
    assert sorted(r["task"] for r in left["data"]) == sorted(
        ["recent done", "old pending", "old running", "schedule definition"])

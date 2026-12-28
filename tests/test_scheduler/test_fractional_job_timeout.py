# SPDX-License-Identifier: Apache-2.0
"""Fractional scheduler.job_timeout: schema, manifest, and the tick start rule with a short budget."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kirak import schemas
from kirak.cli.ddl import generate_create_table
from kirak.core.builtin_models import load_builtin_models
from kirak.core.manifest import SCHEDULER_MODE_TICK, load_manifest
from kirak.scheduler.backends.database import DatabaseBackend
from kirak.scheduler.scheduler import sign_job_payload
from kirak.scheduler.worker import Worker
from tests import no_transaction_db


def _schema_accepts(value):
    return not list(schemas.iter_errors("manifest", {"scheduler": {"job_timeout": value}}))


@pytest.mark.parametrize("value", [0.25, 0.1, 1, 3600])
def test_the_schema_accepts_fractions_and_whole_seconds(value):
    assert _schema_accepts(value)


@pytest.mark.parametrize("value", [0, -1, "0.25"])
def test_the_schema_rejects_zero_negative_and_strings(value):
    assert not _schema_accepts(value)


def test_the_manifest_loads_a_fraction_as_a_number(tmp_path):
    (tmp_path / "kirak.json").write_text(json.dumps({"scheduler": {"job_timeout": 0.25}}), encoding="utf-8")

    assert load_manifest(tmp_path).scheduler.job_timeout == 0.25


@pytest.fixture
async def backend(tmp_path):
    db = no_transaction_db.driver(tmp_path / "db.sqlite")
    await db.connect()
    models = load_builtin_models(["scheduler"], {})
    async with db.acquire() as conn:
        for name in ("scheduler_jobs", "scheduler_cron_locks"):
            for statement in generate_create_table(name, models[name], "sqlite").split(";\n"):
                await conn.execute(statement)
    scheduler = SimpleNamespace(db=db, config=SimpleNamespace(job_timeout=0.25, job_retention_days=7, poll_interval=1))
    backend = DatabaseBackend({}, scheduler)
    await backend.connect()
    yield backend
    await db.disconnect()


def _tick_scheduler(backend, task, job_timeout):
    scheduler = MagicMock()
    scheduler.config = SimpleNamespace(
        mode=SCHEDULER_MODE_TICK, job_timeout=job_timeout, retry_backoff=60, concurrency=4,
        default_queue="default", queues=[], poll_interval=1, max_jobs_per_tick=None,
    )
    scheduler._consumed_queues.return_value = ["default"]
    scheduler._backends = {"db": backend}
    scheduler._cron_registry = {}
    scheduler._registry = {"t": task}
    scheduler._database_backend.return_value = None
    scheduler.run_as.return_value = None
    scheduler.run_hooks = AsyncMock(side_effect=lambda model, hook, payload, user: payload)
    return scheduler


async def test_a_short_job_starts_inside_a_short_tick_budget(backend):
    task = AsyncMock()
    worker = Worker(_tick_scheduler(backend, task, job_timeout=0.25))
    await worker.start()
    await backend.enqueue("t", sign_job_payload("t", {}), run_at=0)

    await worker.run_once(0.3)

    task.assert_awaited_once()


async def test_the_lease_is_whole_seconds_so_a_fraction_rounds_down(backend):
    # int(0.25) + 30: a fractional timeout gives the 30 s margin, never less
    assert backend._lease_seconds() == 30

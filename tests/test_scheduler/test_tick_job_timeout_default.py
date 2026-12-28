# SPDX-License-Identifier: Apache-2.0
"""The default scheduler.job_timeout depends on the mode, and a default tick job starts in a default tick budget."""
import json

import pytest

from kirak.core.manifest import SCHEDULER_MODE_TICK, load_manifest
from kirak.scheduler.router import TICK_DEFAULT_BUDGET_S
from kirak.scheduler.scheduler import check_tick_job_timeout
from kirak.scheduler.worker import Worker
from tests.test_scheduler.test_fractional_job_timeout import _tick_scheduler, backend  # noqa: F401

LOOPS_DEFAULT_JOB_TIMEOUT_S = 3600
TICK_DEFAULT_JOB_TIMEOUT_S = 20


def _manifest_job_timeout(tmp_path, scheduler_section):
    (tmp_path / "kirak.json").write_text(json.dumps({"scheduler": scheduler_section}), encoding="utf-8")
    return load_manifest(tmp_path).scheduler.job_timeout


def test_loops_mode_keeps_the_long_default(tmp_path):
    assert _manifest_job_timeout(tmp_path, {}) == LOOPS_DEFAULT_JOB_TIMEOUT_S


def test_tick_mode_defaults_to_the_tick_job_ceiling(tmp_path):
    assert _manifest_job_timeout(tmp_path, {"mode": SCHEDULER_MODE_TICK}) == TICK_DEFAULT_JOB_TIMEOUT_S


def test_an_explicit_job_timeout_is_kept_in_both_modes(tmp_path):
    assert _manifest_job_timeout(tmp_path, {"job_timeout": 7}) == 7
    assert _manifest_job_timeout(tmp_path, {"mode": SCHEDULER_MODE_TICK, "job_timeout": 7}) == 7


def test_a_default_tick_config_passes_the_startup_check(tmp_path):
    (tmp_path / "kirak.json").write_text(json.dumps({"scheduler": {"mode": SCHEDULER_MODE_TICK}}), encoding="utf-8")
    job_timeout = load_manifest(tmp_path).scheduler.job_timeout

    check_tick_job_timeout(job_timeout)


def test_an_explicit_tick_job_timeout_above_the_ceiling_is_refused(tmp_path):
    job_timeout = _manifest_job_timeout(tmp_path, {"mode": SCHEDULER_MODE_TICK, "job_timeout": 25})

    with pytest.raises(Exception, match="at most 20 s"):
        check_tick_job_timeout(job_timeout)


# Studio's free-tier tick budget. A 20 s job cannot fit it, so the job waits for a larger budget.
FREE_TICK_BUDGET_S = 0.3


async def test_a_default_tick_job_does_not_start_in_the_free_tick_budget(backend, tmp_path):  # noqa: F811
    from unittest.mock import AsyncMock

    from kirak.scheduler.scheduler import sign_job_payload

    job_timeout = _manifest_job_timeout(tmp_path, {"mode": SCHEDULER_MODE_TICK})
    task = AsyncMock()
    worker = Worker(_tick_scheduler(backend, task, job_timeout=job_timeout))
    await worker.start()
    await backend.enqueue("t", sign_job_payload("t", {}), run_at=0)

    await worker.run_once(FREE_TICK_BUDGET_S)

    task.assert_not_awaited()
    async with backend._pool.acquire() as conn:
        cur = await conn.execute("SELECT status FROM scheduler_jobs")
        assert [row["status"] for row in await cur.fetchall()] == ["pending"]


async def test_a_default_tick_job_starts_inside_the_default_tick_budget(backend, tmp_path):  # noqa: F811
    from unittest.mock import AsyncMock

    from kirak.scheduler.scheduler import sign_job_payload

    job_timeout = _manifest_job_timeout(tmp_path, {"mode": SCHEDULER_MODE_TICK})
    task = AsyncMock()
    worker = Worker(_tick_scheduler(backend, task, job_timeout=job_timeout))
    await worker.start()
    await backend.enqueue("t", sign_job_payload("t", {}), run_at=0)

    await worker.run_once(TICK_DEFAULT_BUDGET_S)

    task.assert_awaited_once()

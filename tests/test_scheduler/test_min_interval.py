# SPDX-License-Identifier: Apache-2.0
"""scheduler.min_interval_seconds in tick mode: the shortest gap a cron may have."""
from __future__ import annotations

import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kirak.core.exceptions import ConfigurationError
from kirak.core.manifest import SCHEDULER_MODE_LOOPS, SCHEDULER_MODE_TICK
from kirak.scheduler.cron import check_min_interval, shortest_gap
from kirak.scheduler.router import get_router
from kirak.scheduler.scheduler import SchedulerModule

NOW = 1_800_000_000
HOUR = 3600
DAY = 86400


def test_shortest_gap_of_a_minute_cron_is_a_minute():
    assert shortest_gap("* * * * *", NOW) == 60


def test_shortest_gap_of_a_quarter_hour_cron_is_fifteen_minutes():
    assert shortest_gap("*/15 * * * *", NOW) == 900


def test_shortest_gap_of_an_hourly_cron_is_an_hour():
    assert shortest_gap("0 * * * *", NOW) == HOUR


def test_shortest_gap_of_a_weekday_cron_is_one_day():
    assert shortest_gap("0 9 * * 1-5", NOW) == DAY


@pytest.mark.parametrize("expr, minimum", [
    ("0 * * * *", HOUR),
    ("*/15 * * * *", 900),
    ("0 9 * * 1-5", DAY),
])
def test_a_cron_at_or_above_the_minimum_is_accepted(expr, minimum):
    check_min_interval(expr, minimum, NOW)


@pytest.mark.parametrize("expr, minimum", [
    ("* * * * *", HOUR),
    ("*/15 * * * *", HOUR),
    ("0 * * * *", DAY),
])
def test_a_cron_below_the_minimum_is_refused(expr, minimum):
    with pytest.raises(ValueError, match=f"'{re.escape(expr)}'.*{minimum} s"):
        check_min_interval(expr, minimum, NOW)


def test_a_cron_closer_than_the_minimum_only_in_one_pattern_is_refused():
    # 0 and 59 past the hour fire 59 minutes apart; the minimum is an hour
    with pytest.raises(ValueError, match="fires 60 s apart"):
        check_min_interval("0,59 * * * *", HOUR, NOW)


def test_tick_start_refuses_a_cron_below_the_minimum_and_names_it():
    module = SchedulerModule()
    module._config = SimpleNamespace(mode=SCHEDULER_MODE_TICK, job_timeout=10, min_interval_seconds=HOUR)
    module._cron_registry = {"sweep_inbox": ("* * * * *", lambda payload: None)}
    module._connect_backends = AsyncMock()

    with pytest.raises(ConfigurationError, match="sweep_inbox"):
        module._check_tick_crons()


def test_tick_start_accepts_crons_at_the_minimum():
    module = SchedulerModule()
    module._config = SimpleNamespace(mode=SCHEDULER_MODE_TICK, job_timeout=10, min_interval_seconds=HOUR)
    module._cron_registry = {"digest": ("0 * * * *", lambda payload: None)}

    module._check_tick_crons()


def test_the_tick_scan_runs_once():
    """The scan walks 500 firings per cron -- about 200 ms for a monthly one. Where the app build
    ran it, a Worker's snapshot carries the flag, so no isolate's cold start pays for it again."""
    module = SchedulerModule()
    module._config = SimpleNamespace(mode=SCHEDULER_MODE_TICK, job_timeout=10, min_interval_seconds=HOUR)
    module._cron_registry = {"digest": ("0 * * * *", lambda payload: None)}

    module.check_tick_settings()
    assert module._tick_settings_checked
    module._cron_registry = {"sweep_inbox": ("* * * * *", lambda payload: None)}

    module.check_tick_settings()  # a cron registered after the scan is not scanned again


def test_loops_mode_has_no_minimum():
    module = SchedulerModule()
    module._config = SimpleNamespace(mode=SCHEDULER_MODE_LOOPS, job_timeout=10, min_interval_seconds=HOUR)
    module._cron_registry = {"sweep_inbox": ("* * * * *", lambda payload: None)}

    module._check_tick_crons()


def _scheduler(mode, min_interval=HOUR):
    scheduler = MagicMock()
    scheduler.config = SimpleNamespace(mode=mode, default_queue="default", min_interval_seconds=min_interval)
    scheduler._auth = None
    scheduler._database_backend.return_value = object()
    scheduler._database_provider_name.return_value = "db"
    scheduler._kirak_instance = AsyncMock()
    scheduler._kirak_instance.fetch.return_value = {"data": [{"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", "cron_expression": "0 9 * * 1"}]}
    scheduler._kirak_instance.create.return_value = {"data": {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005"}}
    scheduler.next_due = AsyncMock(return_value=None)
    scheduler.notify_next_due = AsyncMock()
    return scheduler


def _client(scheduler):
    router = get_router(scheduler)
    app = FastAPI()
    app.include_router(router, prefix="/scheduler")
    for route in router.routes:
        for dep in route.dependant.dependencies:
            if dep.call.__name__ == "_admin_or_system":
                app.dependency_overrides[dep.call] = lambda: None
    return TestClient(app)


def test_tick_mode_refuses_a_runtime_schedule_below_the_minimum():
    client = _client(_scheduler(SCHEDULER_MODE_TICK))

    response = client.post("/scheduler/schedules", json={"cron_expression": "* * * * *", "path": "/x"})

    assert response.status_code == 422
    assert "below the minimum" in response.json()["detail"]


@pytest.mark.stub_answers  # its stand-in rows hold only the fields it checks
def test_tick_mode_accepts_a_runtime_schedule_at_the_minimum():
    client = _client(_scheduler(SCHEDULER_MODE_TICK))

    response = client.post("/scheduler/schedules", json={"cron_expression": "0 * * * *", "path": "/x"})

    assert response.status_code == 200, response.text


def test_tick_mode_refuses_a_schedule_update_below_the_minimum():
    client = _client(_scheduler(SCHEDULER_MODE_TICK))

    response = client.put("/scheduler/schedules/0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", json={"cron_expression": "*/5 * * * *"})

    assert response.status_code == 422


@pytest.mark.stub_answers  # its stand-in rows hold only the fields it checks
def test_loops_mode_accepts_a_minute_schedule():
    client = _client(_scheduler(SCHEDULER_MODE_LOOPS))

    response = client.post("/scheduler/schedules", json={"cron_expression": "* * * * *", "path": "/x"})

    assert response.status_code == 200, response.text

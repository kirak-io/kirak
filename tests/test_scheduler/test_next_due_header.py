# SPDX-License-Identifier: Apache-2.0
"""X-Kirak-Next-Due: the write routes hint when the scheduler next has work, in tick mode."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kirak.core.manifest import SCHEDULER_MODE_LOOPS, SCHEDULER_MODE_TICK
from kirak.scheduler.router import NEXT_DUE_HEADER, get_router
from kirak.scheduler.scheduler import sign_schedule

def _schedule_row():
    # Signed per test: the signing key comes from the environment the test sets up (conftest)
    return {
        "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", "queue": "default", "cron_expression": "0 9 * * 1",
        "payload": sign_schedule("0 9 * * 1", "default", {
            "name": "digest", "method": "GET", "path": "/x", "headers": {}, "body": None,
        }),
    }


def _scheduler(mode=SCHEDULER_MODE_TICK, next_due=999):
    scheduler = MagicMock()
    scheduler.config = SimpleNamespace(mode=mode, default_queue="default", min_interval_seconds=900)
    scheduler._auth = None
    scheduler._database_backend.return_value = object()
    scheduler._database_provider_name.return_value = "db"
    scheduler._kirak_instance = AsyncMock()
    scheduler._kirak_instance.fetch.return_value = {"data": [_schedule_row()]}
    scheduler._kirak_instance.create.return_value = {"data": {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005"}}
    scheduler.enqueue = AsyncMock(return_value={"data": {"job_id": "7", "provider": "db", "run_at": 1}})
    scheduler.next_due = AsyncMock(return_value=next_due)
    scheduler.notify_next_due = AsyncMock()
    return scheduler


def _client(scheduler):
    router = get_router(scheduler)
    app = FastAPI()
    app.include_router(router, prefix="/scheduler")
    # Admin access is checked by the route's dependency; these tests are about the header
    for route in router.routes:
        for dep in route.dependant.dependencies:
            if dep.call.__name__ == "_admin_or_system":
                app.dependency_overrides[dep.call] = lambda: None
    return TestClient(app)


WRITES = {
    "enqueue": lambda c: c.post("/scheduler/enqueue", json={"task": "t"}),
    "create schedule": lambda c: c.post("/scheduler/schedules", json={"cron_expression": "0 9 * * 1", "path": "/x"}),
    "run schedule": lambda c: c.post("/scheduler/schedules/0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005/run"),
    "update schedule": lambda c: c.put("/scheduler/schedules/0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", json={"cron_expression": "0 10 * * 1"}),
}


@pytest.mark.stub_answers  # its stand-in rows hold only the fields it checks
@pytest.mark.parametrize("write", WRITES.values(), ids=WRITES.keys())
def test_each_write_carries_the_next_due_hint(write):
    client = _client(_scheduler(next_due=999))

    response = write(client)

    assert response.status_code == 200, response.text
    assert response.headers[NEXT_DUE_HEADER] == "999"


def test_nothing_scheduled_means_no_hint():
    client = _client(_scheduler(next_due=None))

    response = WRITES["enqueue"](client)

    assert response.status_code == 200
    assert NEXT_DUE_HEADER not in response.headers


@pytest.mark.stub_answers  # its stand-in rows hold only the fields it checks
def test_reads_carry_no_hint():
    scheduler = _scheduler()
    client = _client(scheduler)

    response = client.get("/scheduler/schedules/0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005")

    assert response.status_code == 200
    assert NEXT_DUE_HEADER not in response.headers
    scheduler.next_due.assert_not_awaited()


def test_loops_mode_adds_no_hint_and_asks_nothing():
    scheduler = _scheduler(mode=SCHEDULER_MODE_LOOPS)
    client = _client(scheduler)

    response = WRITES["enqueue"](client)

    assert response.status_code == 200
    assert NEXT_DUE_HEADER not in response.headers
    scheduler.next_due.assert_not_awaited()

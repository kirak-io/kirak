# SPDX-License-Identifier: Apache-2.0
"""Schedule rows are signed by the admin API and verified at each tick. A row that a writer
changed without the key is not fired."""
import json
from unittest.mock import AsyncMock
import time

from kirak.scheduler.scheduler import sign_schedule, verified_schedule_payload
from kirak.scheduler.worker import Worker
from tests.test_scheduler.test_worker_db_schedules import _make_scheduler, _row  # noqa: F401

PAYLOAD = {"method": "POST", "path": "/hooks/digest", "headers": {}, "body": None}


def _signed_row(cron_expression="* * * * *", queue="default", payload=PAYLOAD, id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"):
    stored = sign_schedule(cron_expression, queue, payload)
    return _row(id=id, cron_expression=cron_expression, payload=json.dumps(stored), queue=queue)


def _raw_row(payload, id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", cron_expression="* * * * *", queue="default"):
    return {
        "id": id, "cron_expression": cron_expression, "last_run": 0, "queue": queue,
        "payload": json.dumps(payload),
    }


async def test_an_unsigned_row_is_not_fired():
    scheduler = _make_scheduler([_raw_row(PAYLOAD)])

    await Worker(scheduler)._check_db_schedules("default", int(time.time()))

    scheduler.enqueue.assert_not_awaited()


async def test_a_signed_row_is_fired_without_its_signature():
    scheduler = _make_scheduler([_signed_row()])

    await Worker(scheduler)._check_db_schedules("default", int(time.time()))

    scheduler.enqueue.assert_awaited_once()
    assert scheduler.enqueue.call_args.args[0]["payload"] == PAYLOAD


async def test_a_row_whose_cron_changed_after_signing_is_not_fired():
    row = _signed_row(cron_expression="0 9 * * 1")
    row["cron_expression"] = "* * * * *"
    scheduler = _make_scheduler([row])

    await Worker(scheduler)._check_db_schedules("default", int(time.time()))

    scheduler.enqueue.assert_not_awaited()


async def test_a_row_whose_payload_was_edited_is_not_fired():
    stored = sign_schedule("* * * * *", "default", PAYLOAD)
    stored["path"] = "/admin/delete-everything"
    scheduler = _make_scheduler([_raw_row(stored)])

    await Worker(scheduler)._check_db_schedules("default", int(time.time()))

    scheduler.enqueue.assert_not_awaited()


def test_the_verified_payload_drops_the_signature():
    stored = sign_schedule("* * * * *", "default", PAYLOAD)

    assert verified_schedule_payload("* * * * *", "default", stored) == PAYLOAD
    assert verified_schedule_payload("* * * * *", "other", stored) is None


def test_create_stores_a_signature_and_the_response_does_not_show_it():
    from tests.test_scheduler.test_router_schedules import _auth, _make_app, _row as route_row

    client, scheduler = _make_app()
    scheduler._kirak_instance.create.return_value = {"data": {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}}
    scheduler._kirak_instance.fetch.return_value = {"data": [route_row()]}
    with _auth():
        response = client.post("/schedules", json={
            "cron_expression": "0 9 * * 1", "path": "/hooks/digest", "headers": {"X-Trace-Id": "abc"},
        })

    stored = scheduler._kirak_instance.create.call_args.args[1]["payload"]
    assert "_kirak_schedule_signature" in stored
    assert "_kirak_schedule_signature" not in response.json()["data"]["payload"]


async def test_a_manual_run_of_a_row_that_fails_its_signature_is_refused():
    from fastapi import HTTPException

    from kirak.scheduler.router import get_router

    scheduler = _make_scheduler([])
    tampered = _raw_row({"method": "POST", "path": "/admin/delete-everything"}, id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005")
    scheduler._kirak_instance.fetch = AsyncMock(return_value={"data": [tampered]})
    router = get_router(scheduler)
    run = next(r.endpoint for r in router.routes if getattr(r, "path", "").endswith("/run"))

    try:
        await run(5)
    except HTTPException as refusal:
        assert refusal.status_code == 409
    else:
        raise AssertionError("a row that fails its signature was run")
    scheduler.enqueue.assert_not_awaited()

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Tests for kirak/scheduler/worker.py -- Worker._check_db_schedules, the
DB-polled half of the cron loop for schedules created via
/scheduler/schedules (see docs/modules/scheduler.md, "Dynamic
Schedules"). The in-memory _cron_registry half is already covered
elsewhere in this file/module; this covers only the new DB-backed path.
"""
import json
import time
from unittest.mock import AsyncMock, MagicMock

from kirak.core.error_response import create_success_response
from kirak.scheduler.scheduler import sign_schedule
from kirak.scheduler.worker import Worker


def _make_scheduler(rows, enqueue_return="123"):
    scheduler = MagicMock()
    scheduler._kirak_instance = MagicMock()
    scheduler._kirak_instance.fetch = AsyncMock(return_value={"data": rows})
    scheduler._kirak_instance.update = AsyncMock()
    scheduler._db_backend = MagicMock()
    scheduler._db_backend.try_acquire_cron_lock = AsyncMock(return_value=True)
    scheduler._database_backend = MagicMock(return_value=scheduler._db_backend)
    scheduler._database_provider_name = MagicMock(return_value="db")
    scheduler.enqueue = AsyncMock(return_value=create_success_response(data={"job_id": enqueue_return}))
    return scheduler


def _row(id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", cron_expression="* * * * *", last_run=0, payload=None, queue=None):
    # Stored as the admin API stores it: signed over its cron, queue and payload
    raw = payload if payload is not None else {"method": "POST", "path": "/hooks/digest"}
    if isinstance(raw, str):
        raw = json.loads(raw) if raw else {}
    row = {
        "id": id, "cron_expression": cron_expression, "last_run": last_run,
        "payload": json.dumps(sign_schedule(cron_expression, queue, raw)),
    }
    if queue is not None:
        row["queue"] = queue
    return row


class TestCheckDbSchedules:
    async def test_due_schedule_is_enqueued(self):
        row = _row(id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", cron_expression="* * * * *", last_run=0)
        scheduler = _make_scheduler([row])
        worker = Worker(scheduler)

        now = int(time.time())
        await worker._check_db_schedules("default", now)

        scheduler.enqueue.assert_awaited_once()
        params = scheduler.enqueue.call_args.args[0]
        assert params["task"] == "api_call"
        assert params["payload"] == {"method": "POST", "path": "/hooks/digest"}

    async def test_payload_json_string_is_decoded_before_enqueue(self):
        row = _row(payload=json.dumps({"method": "GET", "path": "/hooks/x"}))
        scheduler = _make_scheduler([row])
        worker = Worker(scheduler)

        await worker._check_db_schedules("default", int(time.time()))

        payload_arg = scheduler.enqueue.call_args.args[0]["payload"]
        assert isinstance(payload_arg, dict)
        assert payload_arg["path"] == "/hooks/x"

    async def test_child_row_gets_schedule_id(self):
        row = _row(id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a")
        scheduler = _make_scheduler([row], enqueue_return="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0309")
        worker = Worker(scheduler)

        await worker._check_db_schedules("default", int(time.time()))

        update_calls = scheduler._kirak_instance.update.call_args_list
        schedule_id_update = next(
            c for c in update_calls if c.args[2].get("schedule_id") is not None
        )
        assert schedule_id_update.args[1] == {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0309"}
        assert schedule_id_update.args[2] == {"schedule_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"}

    async def test_definition_last_run_is_advanced(self):
        row = _row(id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a")
        scheduler = _make_scheduler([row])
        worker = Worker(scheduler)

        now = int(time.time())
        await worker._check_db_schedules("default", now)

        update_calls = scheduler._kirak_instance.update.call_args_list
        last_run_update = next(
            c for c in update_calls if "last_run" in c.args[2]
        )
        assert last_run_update.args[1] == {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"}
        assert last_run_update.args[2] == {"last_run": now}

    async def test_not_due_schedule_is_skipped(self):
        # "0 0 1 1 *" -- once a year, Jan 1st -- essentially never due right now.
        row = _row(cron_expression="0 0 1 1 *", last_run=int(time.time()))
        scheduler = _make_scheduler([row])
        worker = Worker(scheduler)

        await worker._check_db_schedules("default", int(time.time()))

        scheduler.enqueue.assert_not_awaited()
        scheduler._kirak_instance.update.assert_not_awaited()

    async def test_lock_held_by_another_instance_skips_enqueue(self):
        row = _row()
        scheduler = _make_scheduler([row])
        scheduler._db_backend.try_acquire_cron_lock = AsyncMock(return_value=False)
        worker = Worker(scheduler)

        await worker._check_db_schedules("default", int(time.time()))

        scheduler.enqueue.assert_not_awaited()

    async def test_lock_is_keyed_by_definition_id(self):
        row = _row(id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0063")
        scheduler = _make_scheduler([row])
        worker = Worker(scheduler)

        now = int(time.time())
        await worker._check_db_schedules("default", now)

        # Claimed per minute fired ("* * * * *": the current minute).
        scheduler._db_backend.try_acquire_cron_lock.assert_awaited_once_with("schedule:0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0063", slot=now - now % 60)

    async def test_fetch_uses_scheduled_status_and_cron_filter(self):
        scheduler = _make_scheduler([])
        worker = Worker(scheduler)

        await worker._check_db_schedules("default", int(time.time()))

        params = scheduler._kirak_instance.fetch.call_args.args[1]
        assert params["cron_expression__is_not_null"] == 1
        assert params["status"] == "scheduled"

    async def test_no_kirak_instance_is_a_noop(self):
        scheduler = MagicMock()
        scheduler._kirak_instance = None
        worker = Worker(scheduler)

        await worker._check_db_schedules("default", int(time.time()))  # must not raise

    async def test_fetch_error_does_not_raise(self):
        scheduler = _make_scheduler([])
        scheduler._kirak_instance.fetch = AsyncMock(side_effect=RuntimeError("db down"))
        worker = Worker(scheduler)

        await worker._check_db_schedules("default", int(time.time()))  # must not raise
        scheduler.enqueue.assert_not_awaited()

    async def test_stored_queue_is_used_over_fallback(self):
        row = _row(id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", queue="bulk")
        scheduler = _make_scheduler([row])
        worker = Worker(scheduler)

        await worker._check_db_schedules("default", int(time.time()))

        params = scheduler.enqueue.call_args.args[0]
        assert params["queue"] == "bulk"

    async def test_fallback_queue_is_used_when_row_has_no_queue(self):
        row = _row(id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001")  # no "queue" key
        scheduler = _make_scheduler([row])
        worker = Worker(scheduler)

        await worker._check_db_schedules("priority", int(time.time()))

        params = scheduler.enqueue.call_args.args[0]
        assert params["queue"] == "priority"

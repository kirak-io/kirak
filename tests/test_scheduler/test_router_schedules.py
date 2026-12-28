# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Tests for kirak/scheduler/router.py -- /scheduler/schedules CRUD and the
/scheduler/jobs cron_expression exclusion filter.

See docs/modules/scheduler.md ("Dynamic Schedules") for the design
these endpoints implement: a "schedule" is a scheduler_jobs row with
cron_expression set, status 'scheduled'/'paused', and a JSON-encoded
`payload` describing {method, path, headers, body}.
"""
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kirak.core.providers import ProviderSet
from kirak.scheduler.scheduler import SchedulerModule

_ADMIN = {"role": "admin", "token": None, "status_code": 200}


def _make_app():
    scheduler = SchedulerModule(db_pool=None)
    scheduler._providers = ProviderSet(scheduler._backend_registry, "db", {"db": {"type": "database"}})
    scheduler._backends = {"db": AsyncMock()}
    # SimpleNamespace, not AsyncMock, for _kirak_instance: an AsyncMock's
    # auto-created `.manifest` attribute would make SchedulerModule.config
    # think a real kirak_instance.manifest.scheduler was provided (see
    # SchedulerModule.config in scheduler.py) and try to read dataclass
    # fields off a Mock instead of falling back to a real SchedulerManifest().
    # SimpleNamespace has no such auto-attribute behavior.
    scheduler._kirak_instance = SimpleNamespace(
        fetch=AsyncMock(), create=AsyncMock(), update=AsyncMock(), delete=AsyncMock(),
        destroy=AsyncMock(),
    )
    app = FastAPI()
    app.include_router(scheduler.router())
    return TestClient(app), scheduler


def _auth():
    dependency = AsyncMock(return_value=_ADMIN)
    return patch(
        "kirak.auth.operations.get_current_user.get_auth_dependency",
        return_value=dependency,
    )


def _row(id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", cron_expression="0 9 * * 1", status="scheduled", last_run=0,
        payload=None, schedule_id=None, queue="default"):
    from kirak.scheduler.scheduler import sign_schedule

    clear = payload or {"method": "POST", "path": "/hooks/digest", "headers": {}, "body": {}}
    return {
        "id": id, "queue": queue, "task": "api_call",
        # Stored as the admin API stores it: signed over its cron, queue and payload
        "payload": json.dumps(sign_schedule(cron_expression, queue, clear)),
        "run_at": 0, "status": status, "priority": 0, "attempts": 0,
        "max_attempts": 3, "error": None, "started_at": None, "completed_at": None,
        "cron_expression": cron_expression, "last_run": last_run,
        "schedule_id": schedule_id,
    }


class TestCreateSchedule:
    def test_missing_cron_expression_is_422(self):
        client, _ = _make_app()
        with _auth():
            response = client.post("/schedules", json={"path": "/hooks/digest"})
        assert response.status_code == 422

    def test_invalid_cron_expression_is_422(self):
        client, _ = _make_app()
        with _auth():
            response = client.post(
                "/schedules", json={"cron_expression": "not a cron", "path": "/hooks/digest"}
            )
        assert response.status_code == 422

    def test_out_of_range_or_never_firing_expression_is_422(self):
        client, _ = _make_app()
        for expr in ("99 99 * * *", "0 0 31 2 *"):
            with _auth():
                response = client.post(
                    "/schedules", json={"cron_expression": expr, "path": "/hooks/digest"}
                )
            assert response.status_code == 422, expr

    def test_missing_path_is_422(self):
        client, _ = _make_app()
        with _auth():
            response = client.post("/schedules", json={"cron_expression": "0 9 * * 1"})
        assert response.status_code == 422

    def test_valid_schedule_is_created(self):
        client, scheduler = _make_app()
        # Like the real kirak.create: only the new id comes back.
        scheduler._kirak_instance.create.return_value = {"data": {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}}
        scheduler._kirak_instance.fetch.return_value = {"data": [_row()]}
        before = int(time.time())
        with _auth():
            response = client.post("/schedules", json={
                "name": "weekly-digest",
                "cron_expression": "0 9 * * 1",
                "method": "post", "path": "/hooks/digest",
                "headers": {"X-Trace-Id": "abc"}, "body": {"n": 1},
            })
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "success"
        assert body["data"]["payload"]["method"] == "POST"
        assert body["data"]["payload"]["path"] == "/hooks/digest"
        assert body["data"]["status"] == "scheduled"
        assert isinstance(body["data"]["next_run_at"], int)
        assert scheduler._kirak_instance.fetch.call_args.args[1]["id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"

        create_call = scheduler._kirak_instance.create.call_args
        created = create_call.args[1]
        assert created["task"] == "api_call"
        assert created["status"] == "scheduled"
        assert created["cron_expression"] == "0 9 * * 1"
        # Not 0: from the epoch almost any expression is already due, so a
        # new schedule would fire on the next tick instead of at its time.
        assert before <= created["last_run"] <= int(time.time())
        assert created["payload"]["method"] == "POST"
        assert created["payload"]["name"] == "weekly-digest"

    def test_name_is_optional(self):
        client, scheduler = _make_app()
        # Like the real kirak.create: only the new id comes back.
        scheduler._kirak_instance.create.return_value = {"data": {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}}
        scheduler._kirak_instance.fetch.return_value = {"data": [_row()]}
        with _auth():
            client.post("/schedules", json={
                "cron_expression": "0 9 * * 1", "path": "/hooks/digest",
            })
        created = scheduler._kirak_instance.create.call_args.args[1]
        assert created["payload"]["name"] is None

    def test_queue_field_is_stored(self):
        client, scheduler = _make_app()
        # Like the real kirak.create: only the new id comes back.
        scheduler._kirak_instance.create.return_value = {"data": {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}}
        scheduler._kirak_instance.fetch.return_value = {"data": [_row()]}
        with _auth():
            client.post("/schedules", json={
                "cron_expression": "0 9 * * 1", "path": "/hooks/digest", "queue": "bulk",
            })
        created = scheduler._kirak_instance.create.call_args.args[1]
        assert created["queue"] == "bulk"

    def test_queue_defaults_to_default_queue_when_omitted(self):
        client, scheduler = _make_app()
        # Like the real kirak.create: only the new id comes back.
        scheduler._kirak_instance.create.return_value = {"data": {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}}
        scheduler._kirak_instance.fetch.return_value = {"data": [_row()]}
        with _auth():
            client.post("/schedules", json={
                "cron_expression": "0 9 * * 1", "path": "/hooks/digest",
            })
        created = scheduler._kirak_instance.create.call_args.args[1]
        assert created["queue"] == scheduler.config.default_queue


class TestListSchedules:
    def test_filters_to_definition_rows(self):
        client, scheduler = _make_app()
        scheduler._kirak_instance.fetch.return_value = {"data": [_row()]}
        with _auth():
            response = client.get("/schedules")
        assert response.status_code == 200
        params = scheduler._kirak_instance.fetch.call_args.args[1]
        assert params["cron_expression__is_not_null"] == 1
        assert response.json()["data"][0]["payload"]["path"] == "/hooks/digest"


class TestGetSchedule:
    def test_not_found_is_404(self):
        client, scheduler = _make_app()
        scheduler._kirak_instance.fetch.return_value = {"data": []}
        with _auth():
            response = client.get("/schedules/0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0063")
        assert response.status_code == 404

    def test_found_decodes_payload(self):
        client, scheduler = _make_app()
        scheduler._kirak_instance.fetch.return_value = {"data": [_row(id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005")]}
        with _auth():
            response = client.get("/schedules/0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005")
        assert response.status_code == 200
        assert isinstance(response.json()["data"]["payload"], dict)


class TestUpdateSchedule:
    def test_not_found_is_404(self):
        client, scheduler = _make_app()
        scheduler._kirak_instance.fetch.return_value = {"data": []}
        with _auth():
            response = client.put("/schedules/0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0063", json={"status": "paused"})
        assert response.status_code == 404

    def test_invalid_status_is_422(self):
        client, scheduler = _make_app()
        scheduler._kirak_instance.fetch.return_value = {"data": [_row()]}
        with _auth():
            response = client.put("/schedules/0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", json={"status": "disabled"})
        assert response.status_code == 422

    def test_queue_can_be_updated(self):
        client, scheduler = _make_app()
        scheduler._kirak_instance.fetch.side_effect = [
            {"data": [_row(id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001")]},
            {"data": [_row(id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001")]},
        ]
        with _auth():
            response = client.put("/schedules/0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", json={"queue": "bulk"})
        assert response.status_code == 200
        update_call = scheduler._kirak_instance.update.call_args
        assert update_call.args[2]["queue"] == "bulk"

    def test_pause_updates_status_only(self):
        client, scheduler = _make_app()
        scheduler._kirak_instance.fetch.side_effect = [
            {"data": [_row(id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", status="scheduled")]},   # existence check
            {"data": [_row(id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", status="paused")]},       # re-fetch after update
        ]
        with _auth():
            response = client.put("/schedules/0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", json={"status": "paused"})
        assert response.status_code == 200
        update_call = scheduler._kirak_instance.update.call_args
        assert update_call.args[2] == {"status": "paused"}

    def test_partial_target_update_preserves_other_payload_fields(self):
        client, scheduler = _make_app()
        original = _row(id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", payload={
            "method": "POST", "path": "/hooks/digest",
            "headers": {"X-API-Key": "kk_test"}, "body": {"n": 1},
        })
        scheduler._kirak_instance.fetch.side_effect = [
            {"data": [original]},
            {"data": [original]},
        ]
        with _auth():
            response = client.put("/schedules/0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", json={"path": "/hooks/digest-v2"})
        assert response.status_code == 200
        updated_payload = scheduler._kirak_instance.update.call_args.args[2]["payload"]
        assert updated_payload["path"] == "/hooks/digest-v2"
        assert updated_payload["headers"] == {"X-API-Key": "kk_test"}
        assert updated_payload["body"] == {"n": 1}


class TestRunSchedule:
    def test_not_found_is_404(self):
        client, scheduler = _make_app()
        scheduler._kirak_instance.fetch.return_value = {"data": []}
        with _auth():
            response = client.post("/schedules/0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0063/run")
        assert response.status_code == 404

    def test_enqueues_api_call_with_schedule_payload(self):
        client, scheduler = _make_app()
        payload = {"method": "POST", "path": "/hooks/digest", "headers": {}, "body": {"n": 1}}
        scheduler._kirak_instance.fetch.return_value = {"data": [_row(id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0003", payload=payload)]}
        scheduler._backends["db"].enqueue.return_value = "42"
        with _auth():
            response = client.post("/schedules/0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0003/run")
        assert response.status_code == 200
        body = response.json()
        assert body["data"]["job_id"] == "42"
        assert isinstance(body["data"]["run_at"], int)

        enqueue_call = scheduler._backends["db"].enqueue.call_args
        assert enqueue_call.kwargs["task"] == "api_call"
        assert enqueue_call.kwargs["payload"]["path"] == "/hooks/digest"

    def test_tags_resulting_job_with_schedule_id(self):
        client, scheduler = _make_app()
        scheduler._kirak_instance.fetch.return_value = {"data": [_row(id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0009")]}
        scheduler._backends["db"].enqueue.return_value = "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f004d"
        with _auth():
            response = client.post("/schedules/0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0009/run")
        assert response.status_code == 200
        update_call = scheduler._kirak_instance.update.call_args
        assert update_call.args[1] == {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f004d"}
        assert update_call.args[2] == {"schedule_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0009"}

    def test_uses_stored_queue_from_schedule_row(self):
        client, scheduler = _make_app()
        scheduler._kirak_instance.fetch.return_value = {"data": [_row(id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0003", queue="bulk")]}
        scheduler._backends["db"].enqueue.return_value = "42"
        with _auth():
            client.post("/schedules/0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0003/run")
        enqueue_call = scheduler._backends["db"].enqueue.call_args
        assert enqueue_call.kwargs["queue"] == "bulk"

    def test_does_not_advance_definitions_last_run(self):
        """Only the automatic worker firing (_check_db_schedules) should
        advance last_run -- a manual run is a one-off and must not perturb
        when the recurring schedule is next considered due."""
        client, scheduler = _make_app()
        scheduler._kirak_instance.fetch.return_value = {"data": [_row(id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0009", last_run=123)]}
        scheduler._backends["db"].enqueue.return_value = "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f004d"
        with _auth():
            response = client.post("/schedules/0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0009/run")
        assert response.status_code == 200
        for call in scheduler._kirak_instance.update.call_args_list:
            assert "last_run" not in call.args[1]


    def test_updates_name(self):
        client, scheduler = _make_app()
        original = _row(id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", payload={
            "name": "old-name", "method": "POST", "path": "/hooks/digest",
            "headers": {}, "body": {},
        })
        scheduler._kirak_instance.fetch.side_effect = [{"data": [original]}, {"data": [original]}]
        with _auth():
            response = client.put("/schedules/0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", json={"name": "new-name"})
        assert response.status_code == 200
        updated_payload = scheduler._kirak_instance.update.call_args.args[2]["payload"]
        assert updated_payload["name"] == "new-name"

    def test_clearing_name_stores_null(self):
        client, scheduler = _make_app()
        original = _row(id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", payload={
            "name": "old-name", "method": "POST", "path": "/hooks/digest",
            "headers": {}, "body": {},
        })
        scheduler._kirak_instance.fetch.side_effect = [{"data": [original]}, {"data": [original]}]
        with _auth():
            response = client.put("/schedules/0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", json={"name": ""})
        assert response.status_code == 200
        updated_payload = scheduler._kirak_instance.update.call_args.args[2]["payload"]
        assert updated_payload["name"] is None


class TestNextRunAt:
    def test_scheduled_row_gets_a_future_next_run_at(self):
        client, scheduler = _make_app()
        scheduler._kirak_instance.fetch.return_value = {
            "data": [_row(id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", cron_expression="*/15 * * * *", status="scheduled")]
        }
        with _auth():
            response = client.get("/schedules")
        row = response.json()["data"][0]
        assert isinstance(row["next_run_at"], int)
        assert row["next_run_at"] > int(time.time())

    def test_paused_row_has_no_next_run_at(self):
        client, scheduler = _make_app()
        scheduler._kirak_instance.fetch.return_value = {
            "data": [_row(id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", cron_expression="*/15 * * * *", status="paused")]
        }
        with _auth():
            response = client.get("/schedules")
        assert response.json()["data"][0]["next_run_at"] is None


class TestDeleteSchedule:
    def test_not_found_is_404(self):
        client, scheduler = _make_app()
        scheduler._kirak_instance.fetch.return_value = {"data": []}
        with _auth():
            response = client.delete("/schedules/0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0063")
        assert response.status_code == 404

    def test_delete_hard_deletes_the_definition(self):
        """scheduler_jobs has no soft_delete, so kirak.delete (soft) would
        raise PermissionDenied on a real database."""
        client, scheduler = _make_app()
        scheduler._kirak_instance.fetch.return_value = {"data": [_row(id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007")]}
        with _auth():
            response = client.delete("/schedules/0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007")
        assert response.status_code == 200
        assert response.json()["data"] == {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007"}
        scheduler._kirak_instance.destroy.assert_called_once_with("scheduler_jobs", {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007"})
        scheduler._kirak_instance.delete.assert_not_called()


class TestListJobsExcludesSchedules:
    def test_excludes_definition_rows(self):
        client, scheduler = _make_app()
        scheduler._kirak_instance.fetch.return_value = {"data": []}
        with _auth():
            response = client.get("/jobs")
        assert response.status_code == 200
        params = scheduler._kirak_instance.fetch.call_args.args[1]
        assert params["cron_expression__is_null"] == 1

    def test_schedule_id_filter_is_passed_through(self):
        client, scheduler = _make_app()
        scheduler._kirak_instance.fetch.return_value = {"data": []}
        with _auth():
            response = client.get("/jobs?schedule_id=0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005")
        assert response.status_code == 200
        params = scheduler._kirak_instance.fetch.call_args.args[1]
        assert params["schedule_id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005"


class TestCanonicalEnvelope:
    @pytest.mark.stub_answers  # its stand-in rows hold only the fields it checks
    def test_list_jobs(self):
        client, scheduler = _make_app()
        scheduler._kirak_instance.fetch.return_value = {"data": [{"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}]}
        with _auth():
            body = client.get("/jobs").json()
        assert body["status"] == "success"
        assert body["statusCode"] == 200
        assert body["data"] == [{"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}]

    def test_cancel_job(self):
        client, scheduler = _make_app()
        scheduler._kirak_instance.update.return_value = {"data": {"updated_count": 1}}
        with _auth():
            body = client.delete("/jobs/0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0004").json()
        assert body["status"] == "success"
        assert body["data"] == {"job_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0004"}

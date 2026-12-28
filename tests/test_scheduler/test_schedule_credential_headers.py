# SPDX-License-Identifier: Apache-2.0
"""A schedule is stored in plain text and re-sent on every firing, so it may not carry credentials."""
import pytest

from tests.test_scheduler.test_router_schedules import _auth, _make_app, _row


@pytest.mark.parametrize("header", ["Authorization", "COOKIE", "Proxy-Authorization", "X-Api-Key", "X-Kirak-Tick-Token"])
def test_create_refuses_a_credential_header(header):
    client, scheduler = _make_app()

    with _auth():
        response = client.post("/schedules", json={
            "cron_expression": "0 9 * * 1", "path": "/hooks/digest", "headers": {header: "secret"},
        })

    assert response.status_code == 422
    scheduler._kirak_instance.create.assert_not_awaited()


def test_update_refuses_a_credential_header():
    client, scheduler = _make_app()
    scheduler._kirak_instance.fetch.return_value = {"data": [_row(id="0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001")]}

    with _auth():
        response = client.put("/schedules/0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", json={"headers": {"Authorization": "Bearer x"}})

    assert response.status_code == 422
    scheduler._kirak_instance.update.assert_not_awaited()


def test_create_still_accepts_an_ordinary_header():
    client, scheduler = _make_app()
    scheduler._kirak_instance.create.return_value = {"data": {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}}
    scheduler._kirak_instance.fetch.return_value = {"data": [_row()]}

    with _auth():
        response = client.post("/schedules", json={
            "cron_expression": "0 9 * * 1", "path": "/hooks/digest", "headers": {"X-Trace-Id": "abc"},
        })

    assert response.status_code == 200, response.text
    scheduler._kirak_instance.create.assert_awaited_once()

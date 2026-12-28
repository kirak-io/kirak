# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The inbox and preference routes on a real SQLite database: each 200 answer matches the answer
the route declares (route_answer), checked by the conftest. The engine has no auth module to
read the token with, so its calls run as system; the routes still check the token's caller."""
import os

import httpx
import pytest

os.environ.setdefault("KIRAK_AUTH_JWT_SECRET_KEY", "test-secret")

from kirak.core.builtin_models import load_builtin_models
from kirak.core.context import as_system
from kirak.notifications.notifications import Notifications
from kirak.notifications.preferences import NotificationPreferences
from tests.db_engines import sqlite_engine
from tests.test_notifications.test_router import _admin_token, _client, _user_token


@pytest.fixture
async def client(tmp_path):
    models = load_builtin_models(["notifications"], {})
    models = {name: models[name] for name in ("notifications", "notification_preferences")}
    engine = await sqlite_engine(tmp_path / "inbox.db", models)
    notifications = Notifications(kirak_instance=engine)
    notifications._preferences = NotificationPreferences(engine, {
        "marketing": {"label": "Offers", "channels": ["email", "push"], "default": False},
        "security_alert": {"channels": ["email"], "locked": True},
    })
    await notifications.send_inbox({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "title": "Hi", "message": "Hello", "data": {"order": 1}})
    await notifications.send_inbox({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "title": "Again", "message": "Hello again"})
    app = _client(notifications).app
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                 headers={"Authorization": f"Bearer {_user_token("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008")}"}) as http:
        yield http
    await engine.db.disconnect()


async def test_every_inbox_and_preference_route_answers_as_declared(client):
    with as_system():
        first = (await client.get("/notifications/inbox", params={"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008"})).json()["data"][0]["id"]
    calls = [
        ("GET", "/inbox/unread", {"params": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008"}}),
        ("GET", "/inbox", {"params": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008"}}),
        ("GET", "/inbox/count/unread", {"params": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008"}}),
        ("PUT", f"/inbox/{first}/read", {"params": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008"}}),
        ("PUT", "/inbox/read-all", {"params": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008"}}),
        ("DELETE", f"/inbox/{first}", {"params": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008"}}),
        ("PUT", "/preferences/channel/email", {"json": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "enabled": False}}),
        ("PUT", "/preferences/channel/email", {"json": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "enabled": True}}),
        ("PUT", "/preferences/event/marketing", {"json": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "channels": {"email": True}}}),
        ("GET", "/preferences", {"params": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008"}}),
        ("GET", "/event-types", {}),
        ("POST", "/preferences/reset", {"json": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008"}}),
    ]
    with as_system():
        statuses = [(m, p, (await client.request(m, f"/notifications{p}", **kw)).status_code) for m, p, kw in calls]
    assert [s for s in statuses if s[2] != 200] == []


async def test_event_types_route_lists_the_declared_types(client):
    with as_system():
        body = (await client.get("/notifications/event-types")).json()
    assert [t["name"] for t in body["data"]] == ["marketing", "security_alert"]
    assert body["data"][0] == {"name": "marketing", "label": "Offers", "description": None,
                               "channels": ["email", "push"], "default": False, "locked": False}


async def test_event_preference_route_saves_per_channel(client):
    with as_system():
        saved = await client.put("/notifications/preferences/event/marketing",
                                 json={"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "channels": {"push": True}})
        events = (await client.get("/notifications/preferences", params={"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008"})).json()["data"]["events"]
    assert saved.json()["data"] == {"event_type": "marketing", "channels": {"push": True}}
    assert events["marketing"]["channels"] == {"email": False, "push": True}
    assert events["security_alert"]["channels"] == {"email": True}


@pytest.mark.parametrize("event_type,body,code", [
    ("nope", {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "channels": {"email": False}}, "UNKNOWN_EVENT_TYPE"),
    ("marketing", {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "channels": {"sms": True}}, "EVENT_CHANNEL_NOT_DECLARED"),
    ("security_alert", {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "channels": {"email": False}}, "EVENT_TYPE_LOCKED"),
    ("marketing", {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "enabled": False}, "MISSING_CHANNELS"),
])
async def test_event_preference_route_refuses_with_400(client, event_type, body, code):
    with as_system():
        response = await client.put(f"/notifications/preferences/event/{event_type}", json=body)
    assert (response.status_code, response.json()["error"]) == (400, code)


async def test_event_preference_route_without_declared_types(tmp_path):
    models = load_builtin_models(["notifications"], {})
    models = {name: models[name] for name in ("notifications", "notification_preferences")}
    engine = await sqlite_engine(tmp_path / "none.db", models)
    notifications = Notifications(kirak_instance=engine)
    notifications._preferences = NotificationPreferences(engine, {})
    app = _client(notifications).app
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                 headers={"Authorization": f"Bearer {_user_token("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008")}"}) as http:
        with as_system():
            refused = await http.put("/notifications/preferences/event/marketing",
                                     json={"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "channels": {"email": False}})
            listed = await http.get("/notifications/event-types")
    await engine.db.disconnect()
    assert (refused.status_code, refused.json()["error"]) == (400, "EVENT_TYPES_NOT_DECLARED")
    assert listed.json()["data"] == []


async def test_send_multi_answers_as_declared(client):
    with as_system():
        response = await client.post(
            "/notifications/send-multi", headers={"Authorization": f"Bearer {_admin_token()}"},
            json={"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "channels": ["in_app", "carrier_pigeon"],
                  "data": {"in_app": {"title": "Order shipped", "message": "On its way"}}})
    assert response.status_code == 200
    assert response.json()["data"]["results"]["carrier_pigeon"]["error"] == "UNKNOWN_CHANNEL"

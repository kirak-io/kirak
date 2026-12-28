# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Router-level test: the global KirakException handler renders the canonical
envelope for a notifications endpoint failure, with no router-local dict-building.
Mirrors tests/test_storage/test_storage_module.py::TestStorageRouterAuth.
"""
import os
from unittest.mock import AsyncMock, MagicMock

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("KIRAK_AUTH_JWT_SECRET_KEY", "test-secret")

from kirak.notifications.router import get_router
from kirak.kirak_instance import create_app
from kirak.core.exceptions import KirakException
from kirak.auth.utils.jwt import generate_access_token


def _client(notifications):
    # No database or Redis behind the module: no token blacklist (TestRevokedTokens supplies one).
    # The auth module the routes resolve callers with: only what get_auth_dependency reads.
    notifications.kirak = None
    notifications.auth = SimpleNamespace(logger=MagicMock(), kirak=None, config=SimpleNamespace(cookie_name=None))
    app = create_app(title="t")
    app.include_router(get_router(notifications), prefix="/notifications")
    return TestClient(app, raise_server_exceptions=False)


def _admin_token():
    return generate_access_token({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "email": "admin@example.com", "role": "admin"})


def _user_token(user_id: int = 1):
    return generate_access_token({"id": user_id, "email": "user@example.com", "role": "user"})


class TestNotificationsRouterErrors:
    def test_send_email_missing_to_renders_canonical_envelope(self):
        # This endpoint has no router-local try/except, so KirakException reaches
        # the global handler.
        notifications = MagicMock()
        notifications.send_email = AsyncMock(
            side_effect=KirakException(
                "Recipient email (to) is required", code="MISSING_TO", status_code=400
            )
        )
        client = _client(notifications)
        token = _admin_token()
        r = client.post(
            "/notifications/send-email",
            json={"subject": "hi"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r.status_code == 400
        body = r.json()
        assert body["status"] == "error"
        assert body["error"] == "MISSING_TO"
        assert "success" not in body

    def test_inbox_unread_fetch_failure_renders_canonical_envelope(self):
        # A router-local try/except here once built its own {"success": False, ...}
        # dict, bypassing the global KirakException handler.
        notifications = MagicMock()
        notifications.inbox.fetch_unread = AsyncMock(
            side_effect=KirakException(
                "Inbox not configured", code="INBOX_NOT_CONFIGURED", status_code=500
            )
        )
        client = _client(notifications)
        token = _user_token("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001")
        r = client.get(
            "/notifications/inbox/unread",
            params={"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r.status_code == 500
        body = r.json()
        assert "success" not in body
        assert body["status"] == "error"
        assert body["error"] == "INBOX_NOT_CONFIGURED"
        assert body["statusCode"] == 500


@pytest.mark.stub_answers  # a stand-in kirak answers {}; test_route_answers.py runs them on SQLite
class TestInboxAndPreferenceRoutesUseTheRealClasses:
    """The routes call NotificationInbox / NotificationPreferences as they are defined (one params
    dict, envelope back). With AsyncMock stand-ins any call shape passed, so all ten routes were 500s."""

    def _client(self):
        from kirak.notifications.inbox import NotificationInbox
        from kirak.notifications.preferences import NotificationPreferences

        kirak = MagicMock()
        kirak.fetch = AsyncMock(return_value={"statusCode": 200, "status": "success", "data": []})
        kirak.count = AsyncMock(return_value={"statusCode": 200, "status": "success", "data": {"count": 3}})
        kirak.update = AsyncMock(return_value={"statusCode": 200, "status": "success", "data": {}})
        kirak.create = AsyncMock(return_value={"statusCode": 200, "status": "success", "data": {}})
        kirak.delete = AsyncMock(return_value={"statusCode": 200, "status": "success", "data": {}})
        kirak.destroy = AsyncMock(return_value={"statusCode": 200, "status": "success", "data": {}})
        notifications = MagicMock()
        notifications.inbox = NotificationInbox(kirak)
        notifications.preferences = NotificationPreferences(kirak, {"marketing": {"channels": ["email"]}})
        return _client(notifications), kirak

    def _call(self, client, method, path, **kwargs):
        headers = {"Authorization": f"Bearer {_user_token('0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a')}"}
        return client.request(method, f"/notifications{path}", headers=headers, **kwargs)

    def test_every_route_answers_200(self):
        client, _ = self._client()
        routes = [
            ("GET", "/inbox/unread", {"params": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"}}),
            ("GET", "/inbox", {"params": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"}}),
            ("GET", "/inbox/count/unread", {"params": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"}}),
            ("PUT", "/inbox/7/read", {"params": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"}}),
            ("PUT", "/inbox/read-all", {"params": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"}}),
            ("DELETE", "/inbox/7", {"params": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"}}),
            ("GET", "/preferences", {"params": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"}}),
            ("PUT", "/preferences/channel/email", {"json": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "enabled": False}}),
            ("PUT", "/preferences/event/marketing", {"json": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "channels": {"email": False}}}),
            ("GET", "/event-types", {}),
            ("POST", "/preferences/reset", {"json": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"}}),
        ]
        failed = [(m, p, self._call(client, m, p, **kw).status_code) for m, p, kw in routes]
        assert [f for f in failed if f[2] != 200] == []

    def test_query_params_reach_the_inbox(self):
        client, kirak = self._client()
        self._call(client, "GET", "/inbox", params={"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "limit": 5, "offset": 10})
        call = kirak.fetch.call_args
        assert (call.args[1]["user_id"], call.kwargs["limit"], call.kwargs["offset"]) == ("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", 5, 10)

    def test_mark_read_targets_the_callers_row(self):
        client, kirak = self._client()
        self._call(client, "PUT", "/inbox/0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007/read", params={"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"})
        assert kirak.update.call_args.args[1] == {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"}

    def test_unread_count_is_not_double_wrapped(self):
        client, _ = self._client()
        body = self._call(client, "GET", "/inbox/count/unread", params={"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"}).json()
        assert body["data"] == {"count": 3}

    def test_preferences_are_not_double_wrapped(self):
        client, _ = self._client()
        body = self._call(client, "GET", "/preferences", params={"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"}).json()
        assert set(body["data"]) == {"channels", "events"}

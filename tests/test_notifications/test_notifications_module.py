# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import pytest
from unittest.mock import AsyncMock, MagicMock

from kirak.core.exceptions import KirakException
from kirak.notifications.notifications import Notifications
from kirak.notifications.operations.send_inbox import _send_inbox


def _make_module():
    n = Notifications.__new__(Notifications)
    n.model_name = "notifications"
    n._logger = MagicMock()
    n.kirak = None
    n._inbox = None
    n._preferences = None
    n.hooks = {}
    return n


_PREF_ENABLED = {"statusCode": 200, "status": "success", "data": {"enabled": True}}


class _AlwaysEnabled:
    async def is_channel_enabled(self, params):
        return _PREF_ENABLED

    async def is_event_enabled(self, params):
        return _PREF_ENABLED


class TestSendInbox:
    async def test_missing_params_raises(self):
        n = _make_module()
        with pytest.raises(KirakException) as ei:
            await _send_inbox(n, "notifications", None)
        assert ei.value.code == "MISSING_PARAMS"
        assert ei.value.status_code == 400

    async def test_missing_user_id_raises(self):
        n = _make_module()
        with pytest.raises(KirakException) as ei:
            await _send_inbox(n, "notifications", {"title": "hi"})
        assert ei.value.code == "MISSING_USER_ID"
        assert ei.value.status_code == 400

    async def test_inbox_not_configured_raises(self, monkeypatch):
        n = _make_module()
        n.run_hooks = AsyncMock(side_effect=lambda *a: a[2])
        monkeypatch.setattr(Notifications, "preferences", property(lambda self: _AlwaysEnabled()))
        monkeypatch.setattr(
            Notifications,
            "inbox",
            property(lambda self: (_ for _ in ()).throw(
                KirakException("In-app notifications require 'notifications' model.",
                                code="INBOX_NOT_CONFIGURED", status_code=500)
            )),
        )
        with pytest.raises(KirakException) as ei:
            await _send_inbox(n, "notifications", {"user_id": 1, "title": "hi", "message": "hi"})
        assert ei.value.code == "INBOX_NOT_CONFIGURED"


class TestSendMulti:
    async def test_missing_channels_raises(self):
        n = _make_module()
        with pytest.raises(KirakException) as ei:
            await n.send_multi({"user_id": 1, "channels": []})
        assert ei.value.code == "MISSING_CHANNELS"
        assert ei.value.status_code == 400

    async def test_partial_success_does_not_raise(self, monkeypatch):
        n = _make_module()
        monkeypatch.setattr(Notifications, "preferences", property(lambda self: _AlwaysEnabled()))
        n.send_email = AsyncMock(side_effect=KirakException("boom", code="EMAIL_ERROR", status_code=500))
        n.send_inbox = AsyncMock(return_value={"statusCode": 200, "status": "success", "data": {"id": 1}})
        result = await n.send_multi({
            "user_id": 1,
            "channels": ["email", "in_app"],
            "data": {"email": {}, "in_app": {}},
        })
        assert result["status"] == "success"
        assert result["data"]["results"]["in_app"]["status"] == "success"
        assert result["data"]["results"]["email"]["status"] == "error"
        assert result["data"]["results"]["email"]["error"] == "EMAIL_ERROR"

    async def test_all_channels_fail_raises(self, monkeypatch):
        n = _make_module()
        monkeypatch.setattr(Notifications, "preferences", property(lambda self: _AlwaysEnabled()))
        n.send_email = AsyncMock(side_effect=KirakException("boom", code="EMAIL_ERROR", status_code=500))
        with pytest.raises(KirakException) as ei:
            await n.send_multi({"user_id": 1, "channels": ["email"], "data": {"email": {}}})
        assert ei.value.code == "MULTI_SEND_FAILED"

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import pytest
from unittest.mock import AsyncMock, MagicMock

from kirak.core.exceptions import KirakException
from kirak.notifications.operations.send_push import _send_push

# Its providers are mocks or stand-ins with placeholder answers: these tests are about the operation's checks
pytestmark = pytest.mark.stub_answers


_PREF_ENABLED = {"statusCode": 200, "status": "success", "data": {"enabled": True}}
_PREF_DISABLED = {"statusCode": 200, "status": "success", "data": {"enabled": False}}


def _make_notifications(push_provider=None):
    n = MagicMock()
    n.logger = MagicMock()
    n._get_push_provider = MagicMock(return_value=push_provider or AsyncMock())
    n.preferences.is_channel_enabled = AsyncMock(return_value=_PREF_ENABLED)
    n.preferences.is_event_enabled = AsyncMock(return_value=_PREF_ENABLED)
    return n


class TestSendPushValidation:
    async def test_missing_params_raises(self):
        with pytest.raises(KirakException) as ei:
            await _send_push(_make_notifications(), "notifications", None, None)
        assert ei.value.code == "MISSING_PARAMS"
        assert ei.value.status_code == 400

    async def test_preference_denied_raises(self):
        notifications = _make_notifications()
        notifications.preferences.is_channel_enabled = AsyncMock(return_value=_PREF_DISABLED)
        with pytest.raises(KirakException) as ei:
            await _send_push(
                notifications, "notifications",
                {"to": "device-token", "title": "hi", "body": "hi", "user_id": 42},
                None,
            )
        assert ei.value.code == "PREFERENCE_DENIED"
        assert ei.value.status_code == 403

    @pytest.mark.parametrize("to", [[], "", None])
    async def test_no_device_token_is_400_before_the_provider_is_called(self, to):
        """To [] reached Expo and answered 500 "delivered to none of 0 token(s)"."""
        provider = AsyncMock()
        with pytest.raises(KirakException) as ei:
            await _send_push(_make_notifications(provider), "notifications", {"to": to, "title": "t"}, None)
        assert (ei.value.code, ei.value.status_code) == ("MISSING_TO", 400)
        provider.send.assert_not_called()


class TestSendPushSuccess:
    async def test_success_returns_envelope(self):
        provider = AsyncMock()
        provider.send = AsyncMock(return_value={"success": True, "success_count": 1, "failure_count": 0})
        notifications = _make_notifications(push_provider=provider)
        result = await _send_push(
            notifications, "notifications",
            {"to": "device-token", "title": "hi", "body": "hi"},
            None,
        )
        assert result["status"] == "success"
        assert result["data"]["success_count"] == 1
        provider.send.assert_awaited_once_with(tokens=["device-token"], title="hi", body="hi", data=None)


class TestSendPushProviderErrors:
    async def test_provider_import_error_raises(self):
        notifications = _make_notifications()
        notifications._get_push_provider = MagicMock(side_effect=ImportError("firebase_admin missing"))
        with pytest.raises(KirakException) as ei:
            await _send_push(
                notifications, "notifications",
                {"to": "device-token", "title": "hi", "body": "hi"},
                None,
            )
        assert ei.value.code == "PROVIDER_NOT_AVAILABLE"
        assert ei.value.status_code == 500

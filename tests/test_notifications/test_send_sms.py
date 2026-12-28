# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import pytest
from unittest.mock import AsyncMock, MagicMock

from kirak.core.exceptions import KirakException
from kirak.notifications.operations.send_sms import _send_sms

# Its providers are mocks or stand-ins with placeholder answers: these tests are about the operation's checks
pytestmark = pytest.mark.stub_answers


_PREF_ENABLED = {"statusCode": 200, "status": "success", "data": {"enabled": True}}
_PREF_DISABLED = {"statusCode": 200, "status": "success", "data": {"enabled": False}}


def _make_notifications(sms_provider=None):
    n = MagicMock()
    n.logger = MagicMock()
    n._get_sms_provider = MagicMock(return_value=sms_provider or AsyncMock())
    n.preferences.is_channel_enabled = AsyncMock(return_value=_PREF_ENABLED)
    n.preferences.is_event_enabled = AsyncMock(return_value=_PREF_ENABLED)
    return n


class TestSendSmsValidation:
    async def test_a_template_name_outside_the_templates_is_400(self, tmp_path):
        """Template traversal answered 500 TEMPLATE_LOAD_ERROR."""
        notifications = _make_notifications()
        notifications.kirak.manifest.assets_path = str(tmp_path)
        with pytest.raises(KirakException) as ei:
            await _send_sms(notifications, "notifications", {"to": "+15550100", "template_name": "../../../../../etc/passwd"}, None)
        assert (ei.value.code, ei.value.status_code) == ("INVALID_TEMPLATE_NAME", 400)

    async def test_missing_params_raises(self):
        with pytest.raises(KirakException) as ei:
            await _send_sms(_make_notifications(), "notifications", None, None)
        assert ei.value.code == "MISSING_PARAMS"
        assert ei.value.status_code == 400

    async def test_missing_message_raises(self):
        with pytest.raises(KirakException) as ei:
            await _send_sms(_make_notifications(), "notifications", {"to": "+15551234567"}, None)
        assert ei.value.code == "MISSING_MESSAGE"
        assert ei.value.status_code == 400

    async def test_preference_denied_raises(self):
        notifications = _make_notifications()
        notifications.preferences.is_channel_enabled = AsyncMock(return_value=_PREF_DISABLED)
        with pytest.raises(KirakException) as ei:
            await _send_sms(
                notifications, "notifications",
                {"to": "+15551234567", "message": "hi", "user_id": 42},
                None,
            )
        assert ei.value.code == "PREFERENCE_DENIED"
        assert ei.value.status_code == 403


class TestSendSmsSuccess:
    async def test_success_returns_envelope(self):
        provider = AsyncMock()
        provider.send = AsyncMock(return_value={"success": True, "message_id": "sms-1"})
        notifications = _make_notifications(sms_provider=provider)
        result = await _send_sms(
            notifications, "notifications",
            {"to": "+15551234567", "message": "hi"},
            None,
        )
        assert result["status"] == "success"
        assert result["data"] == {"message_id": "sms-1"}


class TestSendSmsProviderErrors:
    async def test_provider_generic_error_raises(self):
        provider = AsyncMock()
        provider.send = AsyncMock(side_effect=RuntimeError("carrier down"))
        notifications = _make_notifications(sms_provider=provider)
        with pytest.raises(KirakException) as ei:
            await _send_sms(
                notifications, "notifications",
                {"to": "+15551234567", "message": "hi"},
                None,
            )
        assert ei.value.code == "SMS_ERROR"
        assert ei.value.status_code == 500

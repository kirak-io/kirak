# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import pytest
from unittest.mock import AsyncMock, MagicMock

from kirak.core.exceptions import KirakException
from kirak.notifications.preferences import NotificationPreferences, NoOpPreferences


class TestNotificationPreferences:
    async def test_reset_to_defaults_returns_envelope(self):
        prefs = NotificationPreferences.__new__(NotificationPreferences)
        prefs.kirak = MagicMock()
        prefs._cache = {}
        prefs.kirak.destroy = AsyncMock()
        result = await prefs.reset_to_defaults({"user_id": 1})
        assert result["status"] == "success"
        assert result["data"] == {}
        assert result["message"] == "Preferences reset to defaults"


class TestNoOpPreferences:
    async def test_set_channel_preference_raises(self):
        prefs = NoOpPreferences()
        with pytest.raises(KirakException) as ei:
            await prefs.set_channel_preference({"user_id": 1, "channel": "email", "enabled": True})
        assert ei.value.code == "PREFERENCES_NOT_CONFIGURED"
        assert ei.value.status_code == 503

    async def test_set_event_preference_raises(self):
        prefs = NoOpPreferences()
        with pytest.raises(KirakException) as ei:
            await prefs.set_event_preference({"user_id": 1, "event_type": "marketing", "enabled": True})
        assert ei.value.code == "PREFERENCES_NOT_CONFIGURED"

    async def test_reset_to_defaults_raises(self):
        prefs = NoOpPreferences()
        with pytest.raises(KirakException) as ei:
            await prefs.reset_to_defaults({"user_id": 1})
        assert ei.value.code == "PREFERENCES_NOT_CONFIGURED"

    async def test_is_channel_enabled_returns_envelope_enabled(self):
        prefs = NoOpPreferences()
        result = await prefs.is_channel_enabled({"user_id": 1, "channel": "email"})
        assert result["status"] == "success"
        assert result["data"]["enabled"] is True

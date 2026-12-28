# SPDX-License-Identifier: Apache-2.0
"""In-app notifications and preferences find Kirak's own notification tables where Kirak merges
them -- the CRUD engine's models. kirak.models holds only the app's own models, so an app that
did not declare a notifications model of its own got INBOX_NOT_CONFIGURED on every in-app send."""
from types import SimpleNamespace

import pytest

from kirak.core.exceptions import KirakException
from kirak.notifications.notifications import Notifications


def _module(app_models: dict, engine_models: dict) -> Notifications:
    kirak = SimpleNamespace(models=app_models, _crud_engine=SimpleNamespace(models=engine_models))
    return Notifications(kirak_instance=kirak, auth=None)


def test_the_inbox_uses_the_builtin_notifications_model():
    module = _module({"orders": {}}, {"orders": {}, "notifications": {}, "notification_preferences": {}})
    from kirak.notifications.inbox import NotificationInbox
    assert isinstance(module.inbox, NotificationInbox)


def test_without_the_model_anywhere_the_inbox_is_not_configured():
    module = _module({"orders": {}}, {"orders": {}})
    with pytest.raises(KirakException) as ei:
        module.inbox
    assert ei.value.code == "INBOX_NOT_CONFIGURED"


def test_preferences_use_the_builtin_model():
    module = _module({}, {"notification_preferences": {}})
    from kirak.notifications.preferences import NoOpPreferences
    assert not isinstance(module.preferences, NoOpPreferences)

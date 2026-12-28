# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A send made while one user's request runs (a hook, a custom route) honours the
recipient's opt-outs. The preference check fetched `notification_preferences` as the caller,
the own-row rule hid the recipient's rows, and the recipient read as opted in. The check now
reads as system; who may read or write preferences directly is unchanged."""
import pytest

from kirak.core.builtin_models import load_builtin_models
from kirak.core.context import get_user_context, user_context
from kirak.core.exceptions import KirakException
from kirak.notifications.notifications import Notifications
from kirak.notifications.preferences import NotificationPreferences
from tests.db_engines import sqlite_engine

SENDER = {"role": "user", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007"}
RECIPIENT = {"role": "user", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008"}


@pytest.fixture
async def notifications(tmp_path):
    models = load_builtin_models(["notifications"], {})
    models = {name: models[name] for name in ("notifications", "notification_preferences")}
    engine = await sqlite_engine(tmp_path / "prefs.db", models)
    module = Notifications(kirak_instance=engine)
    module._preferences = NotificationPreferences(engine, {"marketing": {"channels": ["in_app"]}})
    yield module, engine
    await engine.db.disconnect()


async def test_another_users_channel_opt_out_is_respected(notifications):
    module, _ = notifications
    with user_context(RECIPIENT):
        await module.preferences.set_channel_preference({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "channel": "in_app", "enabled": False})
    with user_context(SENDER):
        with pytest.raises(KirakException) as exc:
            await module.send_inbox({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "title": "New like", "message": "Liked your post"})
        assert get_user_context() == SENDER  # the caller's identity is restored afterwards
    assert exc.value.code == "PREFERENCE_DENIED"


async def test_another_users_event_opt_out_is_respected(notifications):
    module, _ = notifications
    with user_context(RECIPIENT):
        await module.preferences.set_event_preference(
            {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "event_type": "marketing", "channels": {"in_app": False}})
    with user_context(SENDER):
        with pytest.raises(KirakException) as exc:
            await module.send_inbox({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "title": "Sale", "message": "50% off", "event_type": "marketing"})
    assert exc.value.code == "PREFERENCE_DENIED"


async def test_a_user_still_cannot_read_another_users_preferences(notifications):
    module, engine = notifications
    with user_context(RECIPIENT):
        await module.preferences.set_channel_preference({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "channel": "email", "enabled": False})
    with user_context(SENDER):
        assert (await engine.fetch("notification_preferences", {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008"}))["data"] == []

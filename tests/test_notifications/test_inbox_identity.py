# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""An in-app notification sent while a signed-in user's request runs (a hook, a custom
route) is created. The module's `notifications` model lets only system and admin create, and
the inbox created rows as the current caller, so such a send was 403. The module now creates
inbox rows as system; who may read them is unchanged."""
import pytest

from kirak.core.builtin_models import load_builtin_models
from kirak.core.context import get_user_context, user_context
from kirak.core.exceptions import PermissionDenied
from kirak.notifications.notifications import Notifications
from tests.db_engines import sqlite_engine

USER = {"role": "user", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007"}
OTHER = {"role": "user", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008"}


@pytest.fixture
async def notifications(tmp_path):
    models = load_builtin_models(["notifications"], {})
    models = {name: models[name] for name in ("notifications", "notification_preferences")}
    engine = await sqlite_engine(tmp_path / "inbox.db", models)
    yield Notifications(kirak_instance=engine), engine
    await engine.db.disconnect()


async def test_a_send_during_a_users_request_is_created(notifications):
    module, _ = notifications
    with user_context(USER):
        result = await module.send_inbox({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "title": "New like", "message": "Liked your post"})
        assert get_user_context() == USER  # the caller's identity is restored afterwards
    assert result["status"] == "success" and result["data"]["id"]


async def test_send_multi_in_app_during_a_users_request(notifications):
    module, _ = notifications
    with user_context(USER):
        result = await module.send_multi({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "channels": ["in_app"], "data": {
            "in_app": {"title": "Order shipped", "message": "On its way", "type": "success"}}})
    assert result["data"]["results"]["in_app"]["status"] == "success"


async def test_the_recipient_reads_it_and_others_do_not(notifications):
    module, engine = notifications
    with user_context(USER):
        await module.send_inbox({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "title": "Hi", "message": "Hello"})
    with user_context(OTHER):
        assert len((await engine.fetch("notifications"))["data"]) == 1
    with user_context(USER):
        assert (await engine.fetch("notifications"))["data"] == []


async def test_a_user_deletes_their_own_notification(notifications):
    """DELETE /notifications/inbox/{id} runs as the caller; the model let only admin delete."""
    module, engine = notifications
    await module.send_inbox({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "title": "Hi", "message": "Hello"})
    with user_context(OTHER):
        row_id = (await engine.fetch("notifications"))["data"][0]["id"]
        result = await module.inbox.delete({"notification_id": row_id, "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008"})
        assert result["status"] == "success"
        assert (await engine.fetch("notifications"))["data"] == []


async def test_a_user_cannot_delete_someone_elses(notifications):
    module, engine = notifications
    await module.send_inbox({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "title": "Hi", "message": "Hello"})
    with user_context(OTHER):
        row_id = (await engine.fetch("notifications"))["data"][0]["id"]
    with user_context(USER):
        try:
            await engine.delete("notifications", {"id": row_id})
        except PermissionDenied:
            pass
    with user_context(OTHER):
        assert len((await engine.fetch("notifications"))["data"]) == 1


async def test_a_user_still_cannot_create_one_directly(notifications):
    _, engine = notifications
    with user_context(USER):
        with pytest.raises(PermissionDenied):
            await engine.create("notifications", {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "title": "x", "message": "x"})


async def test_a_user_counts_their_unread_notifications(notifications):
    """GET /notifications/inbox/count/unread: the model had no count rule, so every caller got 403."""
    module, _ = notifications
    await module.send_inbox({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "title": "Hi", "message": "Hello"})
    await module.send_inbox({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "title": "Hi", "message": "Hello"})
    with user_context(OTHER):
        assert (await module.inbox.count_unread({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008"}))["data"]["count"] == 1


async def test_a_user_resets_their_preferences(notifications):
    """POST /notifications/preferences/reset deleted the rows of a model without soft delete: always 403."""
    module, engine = notifications
    with user_context(OTHER):
        await module.preferences.set_channel_preference({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008", "channel": "email", "enabled": False})
        result = await module.preferences.reset_to_defaults({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008"})
        assert result["status"] == "success"
        assert (await engine.fetch("notification_preferences"))["data"] == []
        assert (await module.preferences.get_all_preferences({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008"}))["data"]["channels"]["email"] is True

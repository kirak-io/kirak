# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""App-declared notification event types (notifications.event_types): undeclared names and
channels are refused, preferences are per event type and channel, opt-in types start off,
locked types are always sent, and an app that declares none keeps event_type as a label.
SQLite always, MySQL and PostgreSQL too with KIRAK_INTEGRATION=1 (tests/docker-compose.yml)."""
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

from kirak.core.builtin_models import load_builtin_models
from kirak.core.context import user_context
from kirak.core.exceptions import KirakException
from kirak.core.manifest import NotificationsManifest
from kirak.notifications.inbox import NotificationInbox
from kirak.notifications.notifications import Notifications
from kirak.notifications.operations._preferences import enforce_preferences
from kirak.notifications.operations.send_email import _send_email
from kirak.notifications.operations.send_im import _send_im
from kirak.notifications.operations.send_inbox import _send_inbox
from kirak.notifications.operations.send_push import _send_push
from kirak.notifications.operations.send_sms import _send_sms
from kirak.notifications.operations.send_webhook import _send_webhook
from kirak.notifications.preferences import NoOpPreferences, NotificationPreferences
from kirak.validation.manifest import check_manifest_basic
from tests.db_engines import ENGINES, connect_config, sqlite_engine

EVENT_TYPES = {
    "network_updates": {"label": "Network updates", "description": "Outages.",
                        "channels": ["email", "sms", "in_app"]},
    "marketing": {"label": "Offers", "channels": ["email", "in_app"], "default": False},
    "security_alert": {"channels": ["email", "in_app"], "locked": True},
}
USER = "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008"


@pytest.fixture(autouse=True)
def _as_recipient():
    # Preference writes run as the recipient (the own-row rule); sends read as system
    with user_context({"role": "user", "user_id": USER, "id": USER}):
        yield


async def _server_engine(name, models):
    from kirak.cli.ddl import generate_create_table
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine

    db = create_database_driver(name, connect_config(name, None, pool_max=4))
    await db.connect()
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            for model, config in models.items():
                await cur.execute(f"DROP TABLE IF EXISTS {config.get('table', model)}")
                for statement in generate_create_table(model, config, name).split(";\n"):
                    if statement.strip():
                        await cur.execute(statement)
    return CrudEngine(models=models, db_pool=db, auth=None)


@pytest_asyncio.fixture(params=ENGINES if os.getenv("KIRAK_INTEGRATION") else ("sqlite",))
async def engine(request, tmp_path):
    models = load_builtin_models(["notifications"], {})
    models = {name: models[name] for name in ("notifications", "notification_preferences")}
    if request.param == "sqlite":
        engine = await sqlite_engine(tmp_path / "events.db", models)
    else:
        engine = await _server_engine(request.param, models)
    yield engine
    await engine.db.disconnect()


def _module(engine, event_types=EVENT_TYPES):
    module = Notifications(kirak_instance=engine)
    module._preferences = NotificationPreferences(engine, event_types)
    return module


def _inbox(event_type, user_id=USER):
    return {"user_id": user_id, "title": "Hi", "message": "Hello", "event_type": event_type}


async def _denied(module, params, channel="in_app"):
    with pytest.raises(KirakException) as exc:
        await enforce_preferences(module, params, channel)
    return exc.value


class TestDeclaredTypesAreStrict:
    async def test_undeclared_event_type_is_a_400(self, engine):
        with pytest.raises(KirakException) as exc:
            await _module(engine).send_inbox(_inbox("marketng"))
        assert (exc.value.code, exc.value.status_code) == ("UNKNOWN_EVENT_TYPE", 400)
        assert exc.value.details["declared"] == list(EVENT_TYPES)

    async def test_undeclared_event_type_is_a_400_without_a_user(self, engine):
        error = await _denied(_module(engine), {"event_type": "marketng"}, "email")
        assert error.code == "UNKNOWN_EVENT_TYPE"

    async def test_channel_the_type_does_not_list_is_a_400(self, engine):
        error = await _denied(_module(engine), {"user_id": USER, "event_type": "marketing"}, "sms")
        assert (error.code, error.status_code) == ("EVENT_CHANNEL_NOT_DECLARED", 400)
        assert error.details == {"event_type": "marketing", "channel": "sms", "channels": ["email", "in_app"]}

    async def test_send_without_event_type_is_not_affected(self, engine):
        result = await _module(engine).send_inbox({"user_id": USER, "title": "Hi", "message": "Hello"})
        assert result["status"] == "success"


class TestPerChannelPreferences:
    async def test_default_type_sends(self, engine):
        result = await _module(engine).send_inbox(_inbox("network_updates"))
        assert result["status"] == "success"

    async def test_opt_out_applies_to_that_channel_only(self, engine):
        module = _module(engine)
        await module.preferences.set_event_preference(
            {"user_id": USER, "event_type": "network_updates", "channels": {"email": False}})
        error = await _denied(module, {"user_id": USER, "event_type": "network_updates"}, "email")
        assert error.code == "PREFERENCE_DENIED"
        assert error.details == {"reason": "user_opted_out_of_network_updates", "channel": "email"}
        await enforce_preferences(module, {"user_id": USER, "event_type": "network_updates"}, "sms")

    async def test_opt_in_type_is_off_until_turned_on(self, engine):
        module = _module(engine)
        error = await _denied(module, _inbox("marketing"))
        assert error.details == {"reason": "user_not_opted_in_to_marketing", "channel": "in_app"}
        await module.preferences.set_event_preference(
            {"user_id": USER, "event_type": "marketing", "channels": {"in_app": True}})
        assert (await module.send_inbox(_inbox("marketing")))["status"] == "success"

    async def test_channel_opt_out_still_applies_to_unlocked_types(self, engine):
        module = _module(engine)
        await module.preferences.set_channel_preference({"user_id": USER, "channel": "in_app", "enabled": False})
        error = await _denied(module, _inbox("network_updates"))
        assert error.details["reason"] == "user_opted_out_of_in_app"

    async def test_saving_again_updates_the_row(self, engine):
        module = _module(engine)
        for enabled in (False, True):
            await module.preferences.set_event_preference(
                {"user_id": USER, "event_type": "network_updates", "channels": {"sms": enabled}})
        rows = (await engine.fetch("notification_preferences", {"user_id": USER}))["data"]
        assert [(r["event_type"], r["channel"], r["enabled"]) for r in rows] == [("network_updates", "sms", True)]


class TestLockedTypes:
    async def test_locked_type_ignores_the_channel_opt_out(self, engine):
        module = _module(engine)
        await module.preferences.set_channel_preference({"user_id": USER, "channel": "in_app", "enabled": False})
        assert (await module.send_inbox(_inbox("security_alert")))["status"] == "success"

    async def test_locked_type_ignores_a_stored_event_row(self, engine):
        module = _module(engine)
        await engine.create("notification_preferences", {"user_id": USER, "preference_type": "event",
                                                         "event_type": "security_alert", "channel": "in_app",
                                                         "enabled": False})
        assert (await module.send_inbox(_inbox("security_alert")))["status"] == "success"

    async def test_locked_type_cannot_be_changed(self, engine):
        with pytest.raises(KirakException) as exc:
            await _module(engine).preferences.set_event_preference(
                {"user_id": USER, "event_type": "security_alert", "channels": {"email": False}})
        assert (exc.value.code, exc.value.status_code) == ("EVENT_TYPE_LOCKED", 400)


class TestSetEventPreferenceValidation:
    @pytest.mark.parametrize("event_type,channels,code", [
        ("nope", {"email": False}, "UNKNOWN_EVENT_TYPE"),
        ("marketing", {"sms": True}, "EVENT_CHANNEL_NOT_DECLARED"),
        ("marketing", {}, "MISSING_CHANNELS"),
        ("marketing", None, "MISSING_CHANNELS"),
        ("marketing", {"email": "yes"}, "INVALID_ENABLED"),
    ])
    async def test_bad_input_is_a_400(self, engine, event_type, channels, code):
        with pytest.raises(KirakException) as exc:
            await _module(engine).preferences.set_event_preference(
                {"user_id": USER, "event_type": event_type, "channels": channels})
        assert (exc.value.code, exc.value.status_code) == (code, 400)


class TestListing:
    async def test_list_event_types_in_declaration_order(self, engine):
        data = (await _module(engine).preferences.list_event_types())["data"]
        assert [t["name"] for t in data] == ["network_updates", "marketing", "security_alert"]
        assert data[2] == {"name": "security_alert", "label": "security_alert", "description": None,
                           "channels": ["email", "in_app"], "default": True, "locked": True}

    async def test_preferences_give_every_type_with_effective_values(self, engine):
        module = _module(engine)
        await module.preferences.set_event_preference(
            {"user_id": USER, "event_type": "network_updates", "channels": {"sms": False}})
        events = (await module.preferences.get_all_preferences({"user_id": USER}))["data"]["events"]
        assert events["network_updates"] == {"label": "Network updates", "description": "Outages.",
                                             "default": True, "locked": False,
                                             "channels": {"email": True, "sms": False, "in_app": True}}
        assert events["marketing"]["channels"] == {"email": False, "in_app": False}
        assert events["security_alert"]["channels"] == {"email": True, "in_app": True}

    async def test_rows_no_longer_declared_are_ignored(self, engine):
        module = _module(engine)
        for event_type, channel in (("old_type", "email"), ("network_updates", None), ("network_updates", "push")):
            await engine.create("notification_preferences", {"user_id": USER, "preference_type": "event",
                                                             "event_type": event_type, "channel": channel,
                                                             "enabled": False})
        events = (await module.preferences.get_all_event_preferences({"user_id": USER}))["data"]
        assert set(events) == set(EVENT_TYPES)
        assert events["network_updates"]["channels"] == {"email": True, "sms": True, "in_app": True}


class TestNoEventTypesDeclared:
    async def test_event_type_is_a_free_form_label(self, engine):
        module = _module(engine, {})
        await module.send_inbox(_inbox("anything_goes"))
        rows = (await engine.fetch("notifications", {"user_id": USER}))["data"]
        assert [r["event_type"] for r in rows] == ["anything_goes"]

    async def test_channel_preferences_still_apply(self, engine):
        module = _module(engine, {})
        await module.preferences.set_channel_preference({"user_id": USER, "channel": "in_app", "enabled": False})
        error = await _denied(module, _inbox("anything_goes"))
        assert error.details["reason"] == "user_opted_out_of_in_app"

    async def test_event_preferences_are_refused(self, engine):
        with pytest.raises(KirakException) as exc:
            await _module(engine, {}).preferences.set_event_preference(
                {"user_id": USER, "event_type": "x", "channels": {"email": False}})
        assert (exc.value.code, exc.value.status_code) == ("EVENT_TYPES_NOT_DECLARED", 400)

    async def test_listings_are_empty(self, engine):
        module = _module(engine, {})
        assert (await module.preferences.list_event_types())["data"] == []
        assert (await module.preferences.get_all_preferences({"user_id": USER}))["data"]["events"] == {}


ALL_CHANNELS = ["email", "sms", "push", "im", "webhook", "in_app"]
CHANNEL_EVENT_TYPES = {
    "account": {"channels": ALL_CHANNELS},
    "alerts": {"channels": ALL_CHANNELS, "locked": True},
    "only_email": {"channels": ["email"]},
    "only_sms": {"channels": ["sms"]},
}
SENDS = {
    "email": (_send_email, {"to": "a@example.com", "subject": "Hi", "html_body": "<p>Hi</p>"}),
    "sms": (_send_sms, {"to": "+14155550001", "message": "Hi"}),
    "push": (_send_push, {"to": ["device-token"], "title": "Hi", "body": "Hi"}),
    "im": (_send_im, {"to": "#general", "text": "Hi"}),
    "webhook": (_send_webhook, {"event": "order.created", "data": {}}),
    "in_app": (_send_inbox, {"title": "Hi", "message": "Hi"}),
}
# in_app needs a recipient before any other check (MISSING_USER_ID)
CHANNELS_WITHOUT_USER = [c for c in ALL_CHANNELS if c != "in_app"]


class _Provider:
    def __init__(self):
        self.calls = 0

    async def send(self, **kwargs):
        self.calls += 1
        return {"success": True, "id": "stub-1"}


def _channel_module(engine):
    provider = _Provider()
    module = SimpleNamespace(
        preferences=NotificationPreferences(engine, CHANNEL_EVENT_TYPES),
        inbox=NotificationInbox(engine),
        logger=MagicMock(),
        config=SimpleNamespace(email_from_address="from@example.com", email_from_name=None,
                               attachment_base_path=None),
        provider=provider,
    )
    for channel in ("email", "sms", "push", "im", "webhook"):
        setattr(module, f"_get_{channel}_provider", lambda _name=None: provider)
    return module


async def _send(module, channel, event_type, user_id=USER):
    operation, params = SENDS[channel]
    params = {**params, "event_type": event_type}
    if user_id is not None:
        params["user_id"] = user_id
    return await operation(module, "notifications", params, None)


async def _refused(module, channel, event_type, user_id=USER):
    with pytest.raises(KirakException) as exc:
        await _send(module, channel, event_type, user_id)
    assert module.provider.calls == 0
    return exc.value


def _other_channel(channel):
    return "sms" if channel == "email" else "email"


@pytest.mark.stub_answers  # the stand-in provider answers with placeholder data
class TestEverySendChannel:
    @pytest.mark.parametrize("channel", ALL_CHANNELS)
    async def test_undeclared_event_type_is_a_400(self, engine, channel):
        error = await _refused(_channel_module(engine), channel, "acount")
        assert (error.code, error.status_code) == ("UNKNOWN_EVENT_TYPE", 400)

    @pytest.mark.parametrize("channel", CHANNELS_WITHOUT_USER)
    async def test_undeclared_event_type_is_a_400_without_a_user(self, engine, channel):
        error = await _refused(_channel_module(engine), channel, "acount", user_id=None)
        assert (error.code, error.status_code) == ("UNKNOWN_EVENT_TYPE", 400)

    @pytest.mark.parametrize("channel", ALL_CHANNELS)
    async def test_channel_the_type_does_not_list_is_a_400(self, engine, channel):
        event_type = "only_sms" if channel == "email" else "only_email"
        error = await _refused(_channel_module(engine), channel, event_type)
        assert (error.code, error.status_code) == ("EVENT_CHANNEL_NOT_DECLARED", 400)
        assert error.details["channel"] == channel

    @pytest.mark.parametrize("channel", CHANNELS_WITHOUT_USER)
    async def test_channel_the_type_does_not_list_is_a_400_without_a_user(self, engine, channel):
        event_type = "only_sms" if channel == "email" else "only_email"
        error = await _refused(_channel_module(engine), channel, event_type, user_id=None)
        assert error.code == "EVENT_CHANNEL_NOT_DECLARED"

    @pytest.mark.parametrize("channel", ALL_CHANNELS)
    async def test_opted_out_channel_is_a_403_while_another_channel_sends(self, engine, channel):
        module = _channel_module(engine)
        await module.preferences.set_event_preference(
            {"user_id": USER, "event_type": "account", "channels": {channel: False}})
        error = await _refused(module, channel, "account")
        assert (error.code, error.status_code) == ("PREFERENCE_DENIED", 403)
        assert error.details == {"reason": "user_opted_out_of_account", "channel": channel}
        result = await _send(module, _other_channel(channel), "account")
        assert result["status"] == "success"

    @pytest.mark.parametrize("channel", ALL_CHANNELS)
    async def test_locked_type_sends_with_the_channel_turned_off(self, engine, channel):
        module = _channel_module(engine)
        await module.preferences.set_channel_preference({"user_id": USER, "channel": channel, "enabled": False})
        assert (await _send(module, channel, "alerts"))["status"] == "success"
        error = await _refused(_channel_module(engine), channel, "account")
        assert error.details["reason"] == f"user_opted_out_of_{channel}"

    @pytest.mark.parametrize("channel", ALL_CHANNELS)
    async def test_failing_preference_lookup_is_logged_and_sends(self, engine, channel):
        module = _channel_module(engine)
        module.preferences.is_channel_enabled = AsyncMock(side_effect=RuntimeError("database down"))
        assert (await _send(module, channel, "account"))["status"] == "success"
        module.logger.warning.assert_called_once()

    @pytest.mark.parametrize("channel", ALL_CHANNELS)
    async def test_failing_lookup_does_not_hide_an_undeclared_event_type(self, engine, channel):
        module = _channel_module(engine)
        module.preferences.is_channel_enabled = AsyncMock(side_effect=RuntimeError("database down"))
        error = await _refused(module, channel, "acount")
        assert error.code == "UNKNOWN_EVENT_TYPE"


class TestSendMulti:
    async def test_bad_channel_for_the_type_fails_before_any_channel_sends(self, engine):
        module = _module(engine)
        with pytest.raises(KirakException) as exc:
            await module.send_multi({"user_id": USER, "channels": ["in_app", "push"], "event_type": "marketing",
                                     "data": {"in_app": {"title": "Hi", "message": "Hello"}}})
        assert exc.value.code == "EVENT_CHANNEL_NOT_DECLARED"
        assert (await engine.fetch("notifications", {"user_id": USER}))["data"] == []

    async def test_locked_type_sends_on_a_channel_the_user_turned_off(self, engine):
        module = _module(engine)
        await module.preferences.set_channel_preference({"user_id": USER, "channel": "in_app", "enabled": False})
        result = await module.send_multi({"user_id": USER, "channels": ["in_app"], "event_type": "security_alert",
                                          "data": {"in_app": {"title": "Hi", "message": "Hello"}}})
        assert result["data"]["results"]["in_app"]["status"] == "success"

    async def test_opted_out_channel_reports_preference_denied(self, engine):
        module = _module(engine)
        result = await module.send_multi({"user_id": USER, "channels": ["in_app", "carrier_pigeon"],
                                          "event_type": "network_updates",
                                          "data": {"in_app": {"title": "Hi", "message": "Hello"}}})
        assert result["data"]["results"]["in_app"]["status"] == "success"
        with pytest.raises(KirakException) as exc:
            await module.send_multi({"user_id": USER, "channels": ["in_app"], "event_type": "marketing",
                                     "data": {"in_app": {"title": "Hi", "message": "Hello"}}})
        assert exc.value.details["results"]["in_app"]["error"] == "PREFERENCE_DENIED"


class TestNoOpPreferences:
    async def test_declared_default_and_locked(self):
        prefs = NoOpPreferences(EVENT_TYPES)
        check = {"user_id": USER, "channel": "email"}
        assert (await prefs.is_event_enabled({**check, "event_type": "marketing"}))["data"]["enabled"] is False
        assert (await prefs.is_event_enabled({**check, "event_type": "security_alert"}))["data"] == {
            "enabled": True, "source": "locked"}
        events = (await prefs.get_all_event_preferences({"user_id": USER}))["data"]
        assert events["marketing"]["channels"] == {"email": False, "in_app": False}

    async def test_undeclared_type_and_channel_are_400s(self):
        prefs = NoOpPreferences(EVENT_TYPES)
        for event_type, channel, code in (("nope", "email", "UNKNOWN_EVENT_TYPE"),
                                          ("marketing", "sms", "EVENT_CHANNEL_NOT_DECLARED")):
            with pytest.raises(KirakException) as exc:
                await prefs.is_event_enabled({"user_id": USER, "event_type": event_type, "channel": channel})
            assert (exc.value.code, exc.value.status_code) == (code, 400)

    async def test_without_declared_types(self):
        prefs = NoOpPreferences()
        with pytest.raises(KirakException) as exc:
            await prefs.is_event_enabled({"user_id": USER, "event_type": "x", "channel": "email"})
        assert exc.value.code == "EVENT_TYPES_NOT_DECLARED"
        assert (await prefs.list_event_types())["data"] == []
        assert (await prefs.get_all_preferences({"user_id": USER}))["data"]["events"] == {}

    async def test_writes_are_refused(self):
        with pytest.raises(KirakException) as exc:
            await NoOpPreferences(EVENT_TYPES).set_event_preference(
                {"user_id": USER, "event_type": "marketing", "channels": {"email": True}})
        assert (exc.value.code, exc.value.status_code) == ("PREFERENCES_NOT_CONFIGURED", 503)

    async def test_module_without_a_database_reads_event_types_from_the_manifest(self):
        manifest = NotificationsManifest(event_types=EVENT_TYPES)
        module = Notifications(kirak_instance=None)
        module._manifest_section = lambda: manifest
        assert isinstance(module.preferences, NoOpPreferences)
        assert module.preferences.event_types_declared()


class TestSchema:
    def _problems(self, event_types):
        data = {"notifications": {"event_types": event_types}}
        return [p for p in check_manifest_basic(data, "kirak.json") if p.code.startswith("schema_")]

    def test_example_config_is_valid(self):
        assert self._problems(EVENT_TYPES) == []

    @pytest.mark.parametrize("event_types", [
        {"Bad-Name": {"channels": ["email"]}},
        {"x" * 65: {"channels": ["email"]}},
        {"ok": {"channels": ["email"], "colour": "red"}},
        {"ok": {}},
        {"ok": {"channels": []}},
        {"ok": {"channels": ["fax"]}},
        {"ok": {"channels": ["email", "email"]}},
        {"ok": {"channels": ["email"], "locked": True, "default": False}},
    ])
    def test_invalid_entries_are_refused(self, event_types):
        assert self._problems(event_types) != []


def test_manifest_loads_event_types():
    from kirak.core.manifest import _build_manifest
    manifest = _build_manifest({"name": "app", "notifications": {"event_types": EVENT_TYPES}}, SimpleNamespace())
    assert manifest.notifications.event_types == EVENT_TYPES

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""User notification preferences manager."""

from typing import Any, Dict, List, Optional, Tuple

from kirak.core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException


SOURCE_LOCKED = "locked"
SOURCE_USER = "user"
SOURCE_DEFAULT = "default"

DEFAULT_ENABLED = True


def _not_declared_error() -> KirakException:
    return KirakException(
        "No notification event types are declared (notifications.event_types in kirak.json)",
        code="EVENT_TYPES_NOT_DECLARED", status_code=400,
    )


def _resolve_entry(name: str, entry: Dict[str, Any]) -> Dict[str, Any]:
    locked = bool(entry.get("locked", False))
    return {
        "name": name,
        "label": entry.get("label") or name,
        "description": entry.get("description"),
        "channels": list(entry.get("channels", [])),
        "default": True if locked else bool(entry.get("default", DEFAULT_ENABLED)),
        "locked": locked,
    }


def require_event_type(event_types: Dict[str, Any], event_type: str,
                       channel: Optional[str] = None) -> Dict[str, Any]:
    """Declared entry for event_type with defaults filled in; 400 if undeclared or channel not listed."""
    if event_type not in event_types:
        raise KirakException(
            f"Unknown notification event type '{event_type}'",
            code="UNKNOWN_EVENT_TYPE", status_code=400,
            details={"event_type": event_type, "declared": list(event_types)},
        )
    entry = _resolve_entry(event_type, event_types[event_type])
    if channel is not None and channel not in entry["channels"]:
        raise KirakException(
            f"Event type '{event_type}' is not sent on {channel}",
            code="EVENT_CHANNEL_NOT_DECLARED", status_code=400,
            details={"event_type": event_type, "channel": channel, "channels": entry["channels"]},
        )
    return entry


def list_event_types(event_types: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every declared event type, in declaration order, with defaults filled in."""
    return [_resolve_entry(name, entry) for name, entry in event_types.items()]


def effective_event_preferences(event_types: Dict[str, Any],
                                saved: Dict[Tuple[str, str], bool]) -> Dict[str, Any]:
    """Per declared type, the value of each channel: locked, else the saved switch, else the default."""
    prefs = {}
    for entry in list_event_types(event_types):
        name = entry["name"]
        channels = {}
        for channel in entry["channels"]:
            if entry["locked"]:
                channels[channel] = True
                continue
            channels[channel] = saved.get((name, channel), entry["default"])
        prefs[name] = {
            "label": entry["label"],
            "description": entry["description"],
            "default": entry["default"],
            "locked": entry["locked"],
            "channels": channels,
        }
    return prefs


def _validate_channel_map(event_type: str, entry: Dict[str, Any], channels: Any) -> None:
    if not isinstance(channels, dict) or not channels:
        raise KirakException(
            "channels must be a non-empty object of channel name to true/false",
            code="MISSING_CHANNELS", status_code=400,
        )
    for channel, enabled in channels.items():
        if channel not in entry["channels"]:
            raise KirakException(
                f"Event type '{event_type}' is not sent on {channel}",
                code="EVENT_CHANNEL_NOT_DECLARED", status_code=400,
                details={"event_type": event_type, "channel": channel, "channels": entry["channels"]},
            )
        if not isinstance(enabled, bool):
            raise KirakException(
                f"channels.{channel} must be true or false",
                code="INVALID_ENABLED", status_code=400,
                details={"channel": channel},
            )


class NotificationPreferences:
    """
    Manages user notification preferences.

    All methods take a single params dict and return the standard Kirak envelope.
    Supports channel-level (email, sms, push, im, webhook, in_app) preferences, and
    event-level preferences per channel for the event types declared in kirak.json
    (notifications.event_types).
    """

    def __init__(self, kirak_instance, event_types: Optional[Dict[str, Any]] = None):
        self.kirak = kirak_instance
        self.event_types = event_types or {}
        self._cache = {}

    # ===========================================================
    # Channel-Level Preferences
    # ===========================================================

    async def is_channel_enabled(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Check if user has enabled a specific channel.

        Default: True (opt-out model).

        Read as system: this is Kirak's check before a send, often made while another
        user's request runs (a hook, a custom route), whose own-row rule would hide the
        recipient's rows and read them as opted in.

        Args:
            params: {'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a', 'channel': 'email'}

        Returns:
            Envelope with data.enabled (bool).
        """
        user_id = params["user_id"]
        channel = params["channel"]

        cache_key = f"channel:{user_id}:{channel}"
        if cache_key in self._cache:
            return create_success_response(data={"enabled": self._cache[cache_key]})

        with as_system():
            result = await self.kirak.fetch("notification_preferences", {
                "user_id": user_id,
                "preference_type": "channel",
                "channel": channel,
            }, limit=1)

        data = result.get("data", [])
        enabled = data[0].get("enabled", True) if data else True

        self._cache[cache_key] = enabled
        return create_success_response(data={"enabled": enabled})

    async def set_channel_preference(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Set channel preference for user.

        Args:
            params: {'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a', 'channel': 'email', 'enabled': False}
        """
        user_id = params["user_id"]
        channel = params["channel"]
        enabled = params["enabled"]

        existing = await self.kirak.fetch("notification_preferences", {
            "user_id": user_id,
            "preference_type": "channel",
            "channel": channel,
        }, limit=1)

        cache_key = f"channel:{user_id}:{channel}"
        self._cache.pop(cache_key, None)

        if existing.get("data"):
            return await self.kirak.update("notification_preferences", {
                "user_id": user_id,
                "preference_type": "channel",
                "channel": channel,
            }, {"enabled": enabled})
        return await self.kirak.create("notification_preferences", {
            "user_id": user_id,
            "preference_type": "channel",
            "channel": channel,
            "enabled": enabled,
        })

    async def get_all_channel_preferences(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Get all channel preferences for user.

        Args:
            params: {'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a'}

        Returns:
            Envelope with data as a dict mapping channel names to enabled status.
            Example: data == {'email': True, 'sms': False, 'push': True, 'im': True, 'webhook': True, 'in_app': True}
        """
        user_id = params["user_id"]

        result = await self.kirak.fetch("notification_preferences", {
            "user_id": user_id,
            "preference_type": "channel",
        })

        prefs = {"email": True, "sms": True, "push": True, "im": True, "webhook": True, "in_app": True}
        for pref in result.get("data", []):
            channel = pref.get("channel")
            if channel:
                prefs[channel] = pref.get("enabled", True)

        return create_success_response(data=prefs)

    # ===========================================================
    # Event-Level Preferences
    # ===========================================================

    def event_types_declared(self) -> bool:
        """True when kirak.json declares notifications.event_types."""
        return bool(self.event_types)

    def require_event_type(self, event_type: str, channel: Optional[str] = None) -> Dict[str, Any]:
        """Declared entry for event_type (defaults filled in); 400 if undeclared or channel not listed."""
        return require_event_type(self.event_types, event_type, channel)

    async def list_event_types(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Every declared event type, in declaration order.

        Returns:
            Envelope with data as a list of
            {'name', 'label', 'description', 'channels', 'default', 'locked'}.
        """
        return create_success_response(data=list_event_types(self.event_types))

    async def is_event_enabled(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Check whether the user gets event_type on channel.

        Locked types are always enabled. Without a row for (user, event type, channel)
        the type's declared default applies. Read as system, like is_channel_enabled.

        Args:
            params: {'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a', 'event_type': 'marketing', 'channel': 'email'}

        Returns:
            Envelope with data.enabled (bool) and data.source: 'locked', 'user' (the
            user's own switch) or 'default' (the declared default).
        """
        user_id = params["user_id"]
        event_type = params["event_type"]
        channel = params["channel"]
        self._require_declared()
        entry = self.require_event_type(event_type, channel)
        if entry["locked"]:
            return create_success_response(data={"enabled": True, "source": SOURCE_LOCKED})

        cache_key = f"event:{user_id}:{event_type}:{channel}"
        if cache_key in self._cache:
            return create_success_response(data=dict(self._cache[cache_key]))

        with as_system():
            result = await self.kirak.fetch("notification_preferences", {
                "user_id": user_id,
                "preference_type": "event",
                "event_type": event_type,
                "channel": channel,
            }, limit=1)

        data = result.get("data", [])
        if data:
            resolved = {"enabled": bool(data[0].get("enabled", entry["default"])), "source": SOURCE_USER}
        else:
            resolved = {"enabled": entry["default"], "source": SOURCE_DEFAULT}

        self._cache[cache_key] = resolved
        return create_success_response(data=dict(resolved))

    async def set_event_preference(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Turn channels of one event type on or off for a user.

        Args:
            params: {'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a', 'event_type': 'marketing', 'channels': {'email': False}}
                channels is a partial map: channels left out keep their value.

        Raises:
            KirakException 400: event types not declared, unknown event type, a channel the
            type does not list, a locked type, an empty or non-boolean channels map.
        """
        user_id = params["user_id"]
        event_type = params["event_type"]
        channels = params.get("channels")
        self._require_declared()
        entry = self.require_event_type(event_type)
        if entry["locked"]:
            raise KirakException(
                f"Event type '{event_type}' is locked and cannot be changed",
                code="EVENT_TYPE_LOCKED", status_code=400, details={"event_type": event_type},
            )
        _validate_channel_map(event_type, entry, channels)

        for channel, enabled in channels.items():
            await self._save_event_row(user_id, event_type, channel, enabled)

        return create_success_response(
            data={"event_type": event_type, "channels": dict(channels)},
            message="Preference saved",
        )

    async def _save_event_row(self, user_id: str, event_type: str, channel: str, enabled: bool) -> None:
        where = {
            "user_id": user_id,
            "preference_type": "event",
            "event_type": event_type,
            "channel": channel,
        }
        existing = await self.kirak.fetch("notification_preferences", where, limit=1)
        self._cache.pop(f"event:{user_id}:{event_type}:{channel}", None)
        if existing.get("data"):
            await self.kirak.update("notification_preferences", where, {"enabled": enabled})
            return
        await self.kirak.create("notification_preferences", {**where, "enabled": enabled})

    async def get_all_event_preferences(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Every declared event type with the user's effective value per channel.

        Rows for event types or channels no longer declared are ignored.

        Args:
            params: {'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a'}

        Returns:
            Envelope with data keyed by event type:
            {'marketing': {'label': ..., 'description': ..., 'default': False,
             'locked': False, 'channels': {'email': False}}}. Empty when no event
            types are declared.
        """
        if not self.event_types_declared():
            return create_success_response(data={})

        result = await self.kirak.fetch("notification_preferences", {
            "user_id": params["user_id"],
            "preference_type": "event",
        })
        saved = {}
        for row in result.get("data", []):
            if row.get("event_type") and row.get("channel"):
                saved[(row["event_type"], row["channel"])] = bool(row.get("enabled"))

        return create_success_response(data=effective_event_preferences(self.event_types, saved))

    def _require_declared(self) -> None:
        if not self.event_types_declared():
            raise _not_declared_error()

    # ===========================================================
    # Utility Methods
    # ===========================================================

    async def get_all_preferences(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Get all preferences for user.

        Args:
            params: {'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a'}

        Returns:
            Envelope with data == {'channels': {...}, 'events': {...}}.
        """
        channels_result = await self.get_all_channel_preferences(params)
        events_result = await self.get_all_event_preferences(params)
        return create_success_response(data={
            "channels": channels_result["data"],
            "events": events_result["data"],
        })

    async def reset_to_defaults(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Reset all preferences to defaults (all enabled).

        Args:
            params: {'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a'}
        """
        user_id = params["user_id"]

        # destroy: the model keeps no deleted rows (soft_delete false), so delete is refused
        await self.kirak.destroy("notification_preferences", {"user_id": user_id})

        self._cache = {k: v for k, v in self._cache.items() if f":{user_id}:" not in k}

        return create_success_response(data={}, message="Preferences reset to defaults")


class NoOpPreferences:
    """
    No-op preferences manager when database is not available.

    Channel checks return enabled=True; event checks return the declared default
    (True for locked types). Write operations raise.
    """

    def __init__(self, event_types: Optional[Dict[str, Any]] = None):
        self.event_types = event_types or {}

    def event_types_declared(self) -> bool:
        return bool(self.event_types)

    def require_event_type(self, event_type: str, channel: Optional[str] = None) -> Dict[str, Any]:
        return require_event_type(self.event_types, event_type, channel)

    async def list_event_types(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return create_success_response(data=list_event_types(self.event_types))

    async def is_channel_enabled(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return create_success_response(data={"enabled": True})

    async def is_event_enabled(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self.event_types_declared():
            raise _not_declared_error()
        entry = self.require_event_type(params["event_type"], params["channel"])
        source = SOURCE_LOCKED if entry["locked"] else SOURCE_DEFAULT
        return create_success_response(data={"enabled": entry["default"], "source": source})

    async def set_channel_preference(self, params: Dict[str, Any]) -> Dict[str, Any]:
        raise KirakException(
            "Preferences not available (database not configured)",
            code="PREFERENCES_NOT_CONFIGURED", status_code=503,
        )

    async def set_event_preference(self, params: Dict[str, Any]) -> Dict[str, Any]:
        raise KirakException(
            "Preferences not available (database not configured)",
            code="PREFERENCES_NOT_CONFIGURED", status_code=503,
        )

    async def get_all_channel_preferences(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return create_success_response(data={"email": True, "sms": True, "push": True, "im": True, "webhook": True, "in_app": True})

    async def get_all_event_preferences(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return create_success_response(data=effective_event_preferences(self.event_types, {}))

    async def get_all_preferences(self, params: Dict[str, Any]) -> Dict[str, Any]:
        channels_result = await self.get_all_channel_preferences(params)
        events_result = await self.get_all_event_preferences(params)
        return create_success_response(data={
            "channels": channels_result["data"],
            "events": events_result["data"],
        })

    async def reset_to_defaults(self, params: Dict[str, Any]) -> Dict[str, Any]:
        raise KirakException(
            "Preferences not available (database not configured)",
            code="PREFERENCES_NOT_CONFIGURED", status_code=503,
        )

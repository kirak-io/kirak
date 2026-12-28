# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Channel and event preference check shared by every send operation."""

from typing import Any, Dict

from kirak.core.exceptions import KirakException

from ..preferences import SOURCE_DEFAULT


async def enforce_preferences(notifications, params: Dict[str, Any], channel: str) -> None:
    """
    Check a send on channel against the app's event types and the recipient's preferences.

    When kirak.json declares notifications.event_types and params["event_type"] is given:
    an undeclared type, or a channel the type does not list, raises 400 (with or without a
    user_id); a locked type is always sent. Then, for params["user_id"], raise
    PREFERENCE_DENIED (403) when the user turned the channel off, or this event type off on
    this channel (or never turned on an opt-in type). Without declared event types,
    event_type is a label and only the channel is checked. A failing preference lookup is
    logged and the send goes ahead.
    """
    preferences = notifications.preferences
    event_type = params.get("event_type")
    check_event = bool(event_type) and preferences.event_types_declared()
    if check_event:
        entry = preferences.require_event_type(event_type, channel)
        if entry["locked"]:
            return

    user_id = params.get("user_id")
    if not user_id:
        return
    try:
        channel_result = await preferences.is_channel_enabled({"user_id": user_id, "channel": channel})
        if not channel_result["data"]["enabled"]:
            raise KirakException(
                f"User has disabled {channel} notifications",
                code="PREFERENCE_DENIED", status_code=403,
                details={"reason": f"user_opted_out_of_{channel}"},
            )
        if not check_event:
            return
        event_result = await preferences.is_event_enabled(
            {"user_id": user_id, "event_type": event_type, "channel": channel})
        if not event_result["data"]["enabled"]:
            raise _event_denied(event_type, channel, event_result["data"].get("source"))
    except KirakException:
        raise
    except Exception as e:
        notifications.logger.warning(f"Preference check failed, sending anyway: {str(e)}")


def _event_denied(event_type: str, channel: str, source: str) -> KirakException:
    if source == SOURCE_DEFAULT:
        return KirakException(
            f"User has not turned on {event_type} notifications by {channel}",
            code="PREFERENCE_DENIED", status_code=403,
            details={"reason": f"user_not_opted_in_to_{event_type}", "channel": channel},
        )
    return KirakException(
        f"User has disabled {event_type} notifications by {channel}",
        code="PREFERENCE_DENIED", status_code=403,
        details={"reason": f"user_opted_out_of_{event_type}", "channel": channel},
    )

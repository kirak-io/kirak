# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Send inbox operation - stores an in-app notification in the notifications model."""

from typing import Any, Dict, Optional

from kirak.core.exceptions import KirakException

from ._preferences import enforce_preferences

INBOX_CHANNEL = "in_app"


async def _send_inbox(
    notifications,
    model_name: str,
    params: Optional[Dict[str, Any]] = None,
    current_user=None
) -> Dict[str, Any]:
    """
    Store an in-app notification, after checking the user's in-app and event preferences.

    Raises KirakException on failure; returns the stored notification's CRUD envelope.
    """
    if not params:
        raise KirakException("Notification parameters are required", code="MISSING_PARAMS", status_code=400)

    user_id = params.get('user_id')
    if not user_id:
        raise KirakException("user_id is required for in-app notifications", code="MISSING_USER_ID", status_code=400)

    await enforce_preferences(notifications, params, INBOX_CHANNEL)

    # inbox.create() already returns the canonical CRUD envelope (kirak.create() under the hood).
    return await notifications.inbox.create(params)

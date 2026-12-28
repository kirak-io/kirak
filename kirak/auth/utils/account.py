# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Account state shared by every sign-in path, and the close windows."""
from datetime import timedelta
from typing import Any, Dict

from kirak.core.exceptions import KirakException, ValidationError

CLOSE_WINDOW_IMMEDIATE = "immediate"
# The time between closing an account and purging its data (auth.account_close_window).
CLOSE_WINDOWS = {
    CLOSE_WINDOW_IMMEDIATE: timedelta(0),
    "24h": timedelta(hours=24),
    "30d": timedelta(days=30),
}
DEFAULT_CLOSE_WINDOW = "30d"

# Drivers return booleans as bool, int or text; NULL means the column default (active).
_ACTIVE_VALUES = (True, "t", "true", "True", 1, "1", None)


def close_window(name: str) -> timedelta:
    if name not in CLOSE_WINDOWS:
        raise ValidationError(f"window must be one of {', '.join(CLOSE_WINDOWS)}, not {name!r}")
    return CLOSE_WINDOWS[name]


def check_can_sign_in(user: Dict[str, Any]) -> None:
    """Refuse a closed or deactivated account. Every path that issues tokens or accepts a
    stored credential calls it, so none of them lets such an account in."""
    if user.get("closed_at"):
        raise KirakException("Account is closed", code="ACCOUNT_CLOSED", status_code=403)
    if user.get("is_active", True) not in _ACTIVE_VALUES:
        raise KirakException("Account is inactive", code="ACCOUNT_INACTIVE", status_code=403)

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
The `access` level of something a caller runs as a whole (an agent, an MCP server):

    Guest   anyone, signed in or not
    User    any signed-in caller (a JWT or an API key)
    Admin   role admin, or system (Kirak's own code; no credential carries it)
    System  role system

access_denial() says why a caller may not, and leaves the error type to the caller: an
HTTP route raises its own 401 / 403, an MCP server answers in its own protocol.

Internal to Kirak: not part of the public API (docs/reference/api-stability.md),
so it may change in any release.
"""
from typing import Any, Optional

GUEST = "Guest"
USER = "User"
ADMIN = "Admin"
SYSTEM = "System"
ACCESS_LEVELS = (GUEST, USER, ADMIN, SYSTEM)

GUEST_ROLE = "guest"
ADMIN_ROLES = frozenset({"admin", "system"})
SYSTEM_ROLE = "system"

AUTHENTICATION_REQUIRED = "Authentication required"
ADMIN_ROLE_REQUIRED = "Admin role required"
SYSTEM_ROLE_REQUIRED = "System role required"


def caller_role(current_user: Any) -> str:
    """The caller's role, "" when there is none. Accepts the resolved user or the auth
    envelope around it ({"data": {...}})."""
    if not isinstance(current_user, dict):
        return ""
    data = current_user.get("data")
    role = (data.get("role") if isinstance(data, dict) else None) or current_user.get("role")
    return str(role or "")


def access_denial(level: str, current_user: Any) -> Optional[str]:
    """None when the caller may use something with this access level, else the reason:
    AUTHENTICATION_REQUIRED (answer 401) or a *_ROLE_REQUIRED message (answer 403)."""
    if level == GUEST:
        return None
    role = caller_role(current_user)
    if role in ("", GUEST_ROLE):
        return AUTHENTICATION_REQUIRED
    if level == ADMIN and role not in ADMIN_ROLES:
        return ADMIN_ROLE_REQUIRED
    if level == SYSTEM and role != SYSTEM_ROLE:
        return SYSTEM_ROLE_REQUIRED
    return None

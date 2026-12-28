# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Caller checks shared by the payments operations."""

from typing import Any, Dict, Optional

from kirak.core.access_levels import ADMIN_ROLES
from kirak.core.exceptions import AuthenticationError, PermissionDenied

PRIVILEGED_ROLES = ADMIN_ROLES
GUEST_ROLE = "guest"


def is_privileged(current_user: Optional[Dict[str, Any]]) -> bool:
    return bool(current_user) and current_user.get("role") in PRIVILEGED_ROLES


def is_limited_caller(payments: Any, current_user: Optional[Dict[str, Any]]) -> bool:
    """An identified caller who is not admin/system while auth is enforced -- the callers
    whose privileged-only inputs (such as platform_fee_percent) must be ignored."""
    role = (current_user or {}).get("role", GUEST_ROLE)
    return payments.require_auth and role != GUEST_ROLE and role not in PRIVILEGED_ROLES


def require_identity(payments: Any, current_user: Optional[Dict[str, Any]]) -> None:
    """Raise when auth is enforced and the caller is a guest; any identified caller passes.
    For operations that concern no particular user."""
    if payments.require_auth and (current_user or {}).get("role", GUEST_ROLE) == GUEST_ROLE:
        raise AuthenticationError("Authentication required")


def authorize(payments: Any, current_user: Optional[Dict[str, Any]], target_user_id: Any) -> None:
    """Raise unless the caller may act for target_user_id. Always enforced: require_auth
    does not relax owner and admin operations.

    Allowed: an admin/system caller, or a caller whose own user_id is target_user_id.
    target_user_id=None makes the operation admin/system only.

    A guest is always refused. There is no exception for in-process code with no HTTP
    request: dispatch() already resolves "no identity set
    anywhere" to a guest role on its own, so authorize() cannot tell an unauthenticated
    HTTP request apart from a script that forgot to set a user context. Code that needs to
    call a Payments operation directly must set a user context first (typically system),
    the same convention Auth and CRUD already use.
    """
    if is_privileged(current_user):
        return
    role = (current_user or {}).get("role", GUEST_ROLE)
    if role == GUEST_ROLE:
        raise AuthenticationError("Authentication required")
    if target_user_id is not None and str(current_user.get("user_id")) == str(target_user_id):
        return
    raise PermissionDenied("Not authorized for this user_id", resource="payments", role=role)


def authorize_checkout(payments: Any, current_user: Optional[Dict[str, Any]], target_user_id: Any) -> None:
    """Checkout operations: with require_auth false, guests may check out. Otherwise
    the same rule as authorize()."""
    if not payments.require_auth:
        return
    authorize(payments, current_user, target_user_id)

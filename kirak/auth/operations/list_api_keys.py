# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""List API keys for the authenticated user -- never returns the token_hash."""
from __future__ import annotations

from typing import Any, Dict, Optional

from kirak.core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import (
    KirakException,
    ValidationError,
    AuthenticationError,
    PermissionDenied,
)
from ..constants import _ADMIN_ROLES
from ..utils.api_key_scopes import stored_scopes
from ..utils.datetime import make_timezone_aware
from ..utils.validation import id_value


def _iso(value) -> Optional[str]:
    """kirak.fetch returns DATETIME columns as ISO strings; normalize to UTC ISO."""
    parsed = make_timezone_aware(value)
    return parsed.isoformat() if parsed else None


async def _list_api_keys(
    auth,
    model_name: str,
    params: Optional[Dict[str, Any]] = None,
    current_user: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Return all API keys belonging to the authenticated user.

    Admin roles (admin, system) may pass user_id to list keys for another user.
    token_hash is never included in the response.
    """
    payload = params or {}

    # Caller identity injected by the router via _kirak_caller after JWT validation.
    caller = payload.get("_kirak_caller") or {}
    caller_role = caller.get("role", "guest")
    caller_id = caller.get("user_id")

    if not caller_id:
        raise AuthenticationError("JWT authentication required")

    target_user_id = payload.get("user_id")
    if target_user_id and str(target_user_id) != str(caller_id):
        if caller_role not in _ADMIN_ROLES:
            raise PermissionDenied("Cannot list another user's API keys")
    else:
        target_user_id = caller_id

    if not target_user_id:
        raise ValidationError("Could not determine target user")

    target_user_id = id_value(target_user_id, "user_id")
    try:
        with as_system():
            result = await auth.kirak.fetch("auth_tokens", {
                "user_id": target_user_id,
                "token_type": "api_key",
            }, order_by="created_at", order="DESC", limit=1000)
        rows = result.get("data") or []
    except Exception as exc:
        auth.logger.error("[LIST_API_KEYS] DB query failed: %s", exc, exc_info=True)
        raise KirakException("Failed to list API keys",
                             code="DATABASE_ERROR", status_code=500)

    keys = []
    for row in rows:
        keys.append({
            "id": row.get("id"),
            "name": row.get("name"),
            "key_prefix": row.get("key_prefix"),
            "scopes": stored_scopes(row.get("scopes")) or None,
            "expires_at": _iso(row.get("expires_at")),
            "last_used_at": _iso(row.get("last_used_at")),
            "created_at": _iso(row.get("created_at")),
        })

    return create_success_response(data=keys, message=f"{len(keys)} API key(s) found")

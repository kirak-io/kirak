# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Create an API key for a user -- stores only the hash, returns raw key once."""
from __future__ import annotations

from datetime import timedelta, timezone
from typing import Any, Dict, Optional

from kirak.core.access_levels import SYSTEM_ROLE
from kirak.core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import (
    KirakException,
    ValidationError,
    AuthenticationError,
    PermissionDenied,
)
from ..constants import _ADMIN_ROLES
from ..utils.api_key import generate_api_key
from ..utils.api_key_scopes import has_admin_scope, refuse_unknown_admin_models, requested_scopes
from ..utils.datetime import get_current_utc, make_timezone_aware
from ..utils.validation import id_value, text_param
from kirak.monitoring.audit import emit_audit_event

_DEFAULT_EXPIRY_DAYS = 365
_ADMIN_ROLE = "admin"


async def _create_api_key(
    auth,
    model_name: str,
    params: Optional[Dict[str, Any]] = None,
    current_user: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Create an API key for the authenticated user.

    Expected params:
        name       (str, optional)  -- human label e.g. "Production App"
        expires_at (str, optional)  -- ISO-8601 datetime; defaults to 365 days from now
        user_id    (int, optional)  -- admin override; defaults to current user; required as system
        scopes     (list, optional) -- ["mcp:<server>", ...]: the key works only on those MCP servers;
                                       "admin:models[:<model>]": only on the admin data routes
                                       (system callers only)

    Returns the raw key exactly once. It cannot be retrieved again.
    """
    payload = params or {}

    # Caller identity is injected by the router via _kirak_caller after JWT validation; the
    # route always sets it, so a call without it that dispatch runs as system (as_system()) is
    # Kirak's own code. Dispatch passes system as current_user and keeps it out of the user
    # context, so the operation reads it from current_user.
    system_mint = "_kirak_caller" not in payload and (current_user or {}).get("role") == SYSTEM_ROLE
    caller = payload.get("_kirak_caller") or {}
    caller_role = SYSTEM_ROLE if system_mint else caller.get("role", "guest")
    caller_id = caller.get("user_id")

    if not caller_id and not system_mint:
        raise AuthenticationError("JWT authentication required")

    # Admin roles may create keys for any user; others only for themselves.
    target_user_id = payload.get("user_id")
    if target_user_id and str(target_user_id) != str(caller_id):
        if caller_role not in _ADMIN_ROLES:
            raise PermissionDenied("Cannot create API key for another user")
    else:
        target_user_id = caller_id

    if not target_user_id:
        raise ValidationError("Could not determine target user")
    target_user_id = id_value(target_user_id, "user_id")

    name = text_param(payload, "name") or None
    # Stored as a UTC datetime: MySQL DATETIME rejects ISO strings with "T" and an offset.
    given_expiry = payload.get("expires_at") or None
    if given_expiry is None:
        expires_at = get_current_utc() + timedelta(days=_DEFAULT_EXPIRY_DAYS)
    else:
        expires_at = make_timezone_aware(given_expiry)
        if expires_at is None:
            raise ValidationError("expires_at must be an ISO-8601 datetime")
        expires_at = expires_at.astimezone(timezone.utc)

    scopes = requested_scopes(payload.get("scopes"))
    if has_admin_scope(scopes):
        await _check_admin_scopes(auth, scopes, target_user_id, system_mint)
    raw_key, key_hash, key_prefix = generate_api_key()

    try:
        with as_system():
            result = await auth.kirak.create("auth_tokens", {
                "user_id": target_user_id,
                "token_hash": key_hash,
                "token_type": "api_key",
                "name": name,
                "key_prefix": key_prefix,
                "expires_at": expires_at,
                "scopes": scopes,
                "ip_address": None,
                "user_agent": None,
            })
    except Exception as exc:
        auth.logger.error("[CREATE_API_KEY] DB insert failed: %s", exc, exc_info=True)
        raise KirakException("Failed to create API key",
                             code="DATABASE_ERROR", status_code=500)

    record_id = (result.get("data") or {}).get("id")

    auth.logger.info("[CREATE_API_KEY] API key created for user_id=%s prefix=%s", target_user_id, key_prefix)
    emit_audit_event(
        "auth.api_key.created",
        actor_id=str(caller_id) if caller_id else SYSTEM_ROLE,
        metadata={"key_prefix": key_prefix, "target_user_id": str(target_user_id), "name": name, "scopes": scopes},
    )

    return create_success_response(
        data={
            "id": record_id,
            "api_key": raw_key,
            "key_prefix": key_prefix,
            "name": name,
            "expires_at": expires_at.isoformat(),
            "scopes": scopes,
            "created_at": get_current_utc().isoformat(),
        },
        message="API key created. Store the key securely -- it will not be shown again.",
    )


async def _check_admin_scopes(auth, scopes, target_user_id, system_mint: bool) -> None:
    """admin:* scopes open the admin data routes, so only Kirak's own code mints them: any
    signed-in admin may call the HTTP route, and could otherwise mint a key that reads every
    internal table. They narrow an admin key, so its user must be an admin."""
    if not system_mint:
        raise PermissionDenied("admin:* scopes can be minted only by Kirak's own code, as system")
    # The CRUD engine's models: the app's plus Kirak's own tables (users, payments, ...)
    refuse_unknown_admin_models(scopes, auth.kirak._crud_engine.models)
    with as_system():
        result = await auth.kirak.fetch("users", {"id": target_user_id}, limit=1)
    rows = result.get("data") or []
    if not rows or rows[0].get("role") != _ADMIN_ROLE:
        raise ValidationError("admin:* scopes need a user with the admin role", field="user_id")

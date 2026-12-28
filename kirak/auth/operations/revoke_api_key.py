# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Revoke an API key -- deletes the auth_tokens row and purges any Redis cache."""
from __future__ import annotations

import os
from typing import Any, Dict, Optional

from kirak.core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import (
    KirakException,
    ValidationError,
    AuthenticationError,
    PermissionDenied,
    NotFoundError,
)
from kirak.monitoring.audit import emit_audit_event
from ..constants import _ADMIN_ROLES
from ..utils.validation import id_value, text_param


async def _revoke_api_key(
    auth,
    model_name: str,
    params: Optional[Dict[str, Any]] = None,
    current_user: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Revoke an API key by its id or key_prefix.

    Expected params (one required):
        id         (int) -- auth_tokens primary key
        key_prefix (str) -- first 10 chars of the key shown at creation

    Non-admin users can only revoke their own keys.
    """
    payload = params or {}

    # Caller identity injected by the router via _kirak_caller after JWT validation.
    caller = payload.get("_kirak_caller") or {}
    caller_role = caller.get("role", "guest")
    caller_id = caller.get("user_id")

    if not caller_id:
        raise AuthenticationError("JWT authentication required")

    record_id = payload.get("id")
    key_prefix = text_param(payload, "key_prefix") or None

    if not record_id and not key_prefix:
        raise ValidationError("Provide id or key_prefix")

    if record_id:
        lookup_params = {"id": id_value(record_id, "id"), "token_type": "api_key"}
    else:
        lookup_params = {"key_prefix": key_prefix, "token_type": "api_key"}
    # Fetch the record to confirm ownership before deleting.
    try:
        with as_system():
            result = await auth.kirak.fetch("auth_tokens", lookup_params, limit=1)
        row = result["data"][0] if result.get("data") else None
    except Exception as exc:
        auth.logger.error("[REVOKE_API_KEY] DB lookup failed: %s", exc, exc_info=True)
        raise KirakException("Failed to look up API key",
                             code="DATABASE_ERROR", status_code=500)

    if not row:
        raise NotFoundError("API key not found")

    if caller_role not in _ADMIN_ROLES and str(row.get("user_id")) != str(caller_id):
        raise PermissionDenied("Cannot revoke another user's API key")

    token_hash = row.get("token_hash")
    db_record_id = row.get("id")

    # Delete the auth_tokens row.
    try:
        with as_system():
            await auth.kirak.destroy("auth_tokens", {"id": db_record_id})
    except Exception as exc:
        auth.logger.error("[REVOKE_API_KEY] DB delete failed: %s", exc, exc_info=True)
        raise KirakException("Failed to revoke API key",
                             code="DATABASE_ERROR", status_code=500)

    # Purge Redis cache immediately so the key stops working within milliseconds.
    if token_hash:
        try:
            redis_url = os.getenv("KIRAK_REDIS_URL", "").strip()
            if redis_url:
                from ..utils.redis_client import get_redis_client
                from kirak.core.utils.redis_keys import redis_key
                client = await get_redis_client()
                if client:
                    await client.delete(redis_key("apikey", token_hash))
        except Exception as exc:
            auth.logger.warning("[REVOKE_API_KEY] Redis cache purge failed (non-fatal): %s", exc)

    emit_audit_event("auth.api_key_revoked", actor_id=str(caller_id),
                     metadata={"key_id": db_record_id, "key_owner_id": str(row.get("user_id"))})
    auth.logger.info("[REVOKE_API_KEY] Revoked API key id=%s", db_record_id)

    return create_success_response(
        data={"id": db_record_id}, message="API key revoked successfully")

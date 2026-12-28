# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Rotate keys -- admin or system: re-encrypt every stored secret with the first key of
KIRAK_AUTH_ENCRYPTION_KEYS, in the background (utils/key_rotation.py).

Expected params:
  batch_size    -- rows per table per batch (default 100, at most 1000)
  pause_seconds -- wait between batches (default 0, at most 3600)
"""
from typing import Any, Dict, Optional

from kirak.core.access_levels import ADMIN_ROLES, GUEST_ROLE
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import PermissionDenied, ValidationError
from kirak.monitoring.audit import emit_audit_event

from ..utils import key_rotation


def _bounded_int(payload: Dict[str, Any], name: str, default: int, low: int, high: int) -> int:
    value = payload.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValidationError(f"{name} must be a whole number from {low} to {high}")
    return value


async def _rotate_keys(auth, model_name: str, params: Optional[Dict[str, Any]] = None,
                       current_user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    payload = params or {}
    # The router passes the caller as _kirak_caller; direct calls from app code use current_user.
    caller = payload.get("_kirak_caller") or current_user or {}
    role = caller.get("role", GUEST_ROLE)
    if role not in ADMIN_ROLES:
        raise PermissionDenied("Admin role required")
    batch_size = _bounded_int(payload, "batch_size", key_rotation.DEFAULT_BATCH_SIZE, 1, key_rotation.MAX_BATCH_SIZE)
    pause_seconds = _bounded_int(payload, "pause_seconds", 0, 0, key_rotation.MAX_PAUSE_SECONDS)

    old_keys = key_rotation.old_key_ids()
    if not old_keys:
        return create_success_response(data={"started": False, "old_key_ids": []},
                                       message="The keyring has one key: there is nothing to rotate")
    runs_on = await key_rotation.start(auth, batch_size, pause_seconds)
    emit_audit_event("auth.key_rotation_started", actor_id=str(caller.get("user_id") or role),
                     metadata={"old_key_ids": old_keys, "batch_size": batch_size, "pause_seconds": pause_seconds})
    return create_success_response(
        data={"started": True, "runs_on": runs_on, "old_key_ids": old_keys},
        message="Key rotation started; the log says when it finishes and which keys can be removed",
        status_code=202,
    )

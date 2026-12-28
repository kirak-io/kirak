# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Disable MFA -- remove every authenticator and the backup codes of the current user.

Expected params:
  {
    "code": "123456"   # a code from any authenticator, or a backup code, to confirm intent
  }
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from kirak.core.error_response import create_success_response
from kirak.core.exceptions import ValidationError
from kirak.monitoring.audit import emit_audit_event

from ..utils import mfa


async def _disable_mfa(
    auth,
    model_name: str,
    params: Optional[Dict[str, Any]] = None,
    current_user: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    payload = params or {}
    _, user_id = mfa.caller_id(payload, current_user)
    code = str(payload.get("code", "")).strip()
    if not code:
        raise ValidationError("MFA code required to disable MFA")
    if not await mfa.mfa_enabled(auth.kirak, user_id):
        raise ValidationError("MFA is already disabled")

    await mfa.check_code(auth, user_id, code)
    await mfa.turn_off(auth.kirak, user_id)
    emit_audit_event("auth.mfa_disabled", actor_id=str(user_id))
    return create_success_response(data={"enabled": False}, message="MFA disabled successfully")

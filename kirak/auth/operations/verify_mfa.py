# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Verify MFA -- check a code from an authenticator app.

Used in two contexts:
1. **Activate** (`action="activate"`, the default): after setup_mfa, the first code from the new
   app confirms it. Only that app's code is accepted, not a backup code or another app's code, so
   an authenticator is never confirmed without proof the user scanned it. `method_id` names it;
   omitted, the one waiting for confirmation.
2. **Step-up** (`action="login"`): a code from any confirmed authenticator, or a backup code,
   for an already signed-in session.

Expected params:
  {
    "code": "123456",                  # 6-digit TOTP or 10-char backup code
    "action": "activate"|"login",      # default: "activate"
    "method_id": 3                     # activate only, optional
  }
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from kirak.core.error_response import create_success_response
from kirak.core.exceptions import AuthenticationError, NotFoundError, ValidationError

from ..utils import mfa

ACTIONS = ("activate", "login")


async def _activate(auth, user_id: Any, code: str, method_id: Any) -> Dict[str, Any]:
    pending = await mfa.pending_methods(auth.kirak, user_id)
    if method_id is not None:
        pending = [m for m in pending if str(m["id"]) == str(method_id)]
    if not pending:
        raise NotFoundError("No authenticator is waiting to be activated: call setup-mfa first")
    method = pending[-1]
    await mfa.count_attempt(auth, user_id)
    secret = mfa._decrypt_totp_secret(method.get("totp_secret") or "", user_id)
    step = mfa.matching_step(secret, code, method.get("last_used_step") or 0)
    if step is None or not await mfa.claim_step(auth.kirak, method, step, {"confirmed_at": mfa.utc_now()}):
        raise AuthenticationError("Invalid or expired MFA code", code="INVALID_MFA_CODE")
    await mfa.clear_attempts(auth, user_id)
    return create_success_response(data={"enabled": True, "method_id": method["id"]},
                                   message="MFA activated successfully")


async def _verify_mfa(
    auth,
    model_name: str,
    params: Optional[Dict[str, Any]] = None,
    current_user: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    payload = params or {}
    _, user_id = mfa.caller_id(payload, current_user)
    code = str(payload.get("code", "")).strip()
    action = str(payload.get("action", "activate")).lower()
    if not code:
        raise ValidationError("MFA code is required")
    if action not in ACTIONS:
        raise ValidationError(f"action must be one of: {', '.join(ACTIONS)}")

    if action == "activate":
        return await _activate(auth, user_id, code, payload.get("method_id"))

    if not await mfa.mfa_enabled(auth.kirak, user_id):
        raise NotFoundError("MFA is not set up for this account")
    used = await mfa.check_code(auth, user_id, code)
    backup_used = used == "backup"
    remaining = await mfa.backup_codes_remaining(auth.kirak, user_id) if backup_used else None
    return create_success_response(
        data={"backup_code_used": backup_used, "backup_codes_remaining": remaining},
        message="MFA verified successfully",
    )

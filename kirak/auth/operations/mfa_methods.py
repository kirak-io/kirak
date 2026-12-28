# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
The signed-in user's authenticators: list them, remove one, and replace the backup codes.

Removing a confirmed authenticator or replacing the backup codes needs a code from any
authenticator, or a backup code (a lost phone is removed with a backup code). Removing the last
confirmed authenticator turns MFA off, as disable_mfa does.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from kirak.core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import NotFoundError, ValidationError

from ..utils import mfa
from ..utils.datetime import make_timezone_aware

_DATES = ("created_at", "confirmed_at", "last_used_at")


def _iso(value: Any) -> Optional[str]:
    parsed = make_timezone_aware(value)
    return parsed.isoformat() if parsed else None


def _required_code(payload: Dict[str, Any]) -> str:
    code = str(payload.get("code", "")).strip()
    if not code:
        raise ValidationError("MFA code is required: a code from one of your authenticators, or a backup code")
    return code


async def _list_mfa_methods(auth, model_name: str, params: Optional[Dict[str, Any]] = None,
                            current_user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    _, user_id = mfa.caller_id(params or {}, current_user)
    kirak = auth.kirak
    rows = await mfa.methods(kirak, user_id)
    methods = [{"id": row["id"], "name": row.get("name"), **{key: _iso(row.get(key)) for key in _DATES}}
               for row in rows]
    return create_success_response(data={
        "enabled": bool(rows),
        "methods": methods,
        "backup_codes_remaining": await mfa.backup_codes_remaining(kirak, user_id) if rows else 0,
    })


async def _remove_mfa_method(auth, model_name: str, params: Optional[Dict[str, Any]] = None,
                             current_user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    payload = params or {}
    _, user_id = mfa.caller_id(payload, current_user)
    kirak = auth.kirak
    method_id = payload.get("method_id")
    with as_system():
        rows = (await kirak.fetch(mfa.METHODS_MODEL, {
            "id": method_id,
            "user_id": user_id,
        }, limit=1)).get("data") or []
    if method_id is None or not rows:
        raise NotFoundError("No such authenticator for this account")
    if rows[0].get("confirmed_at"):
        # A pending one protects nothing yet, so it is removed without a code.
        await mfa.check_code(auth, user_id, _required_code(payload))
    with as_system():
        await kirak.destroy(mfa.METHODS_MODEL, {"id": method_id, "user_id": user_id})
    enabled = await mfa.mfa_enabled(kirak, user_id)
    if not enabled:
        await mfa.turn_off(kirak, user_id)
    return create_success_response(data={"method_id": method_id, "enabled": enabled},
                                   message="Authenticator removed")


async def _regenerate_backup_codes(auth, model_name: str, params: Optional[Dict[str, Any]] = None,
                                   current_user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    payload = params or {}
    _, user_id = mfa.caller_id(payload, current_user)
    if not await mfa.mfa_enabled(auth.kirak, user_id):
        raise ValidationError("MFA is not on for this account")
    await mfa.check_code(auth, user_id, _required_code(payload))
    codes = await mfa.replace_backup_codes(auth.kirak, user_id)
    return create_success_response(data={"backup_codes": codes},
                                   message="New backup codes: the old ones no longer work. Save these now.")

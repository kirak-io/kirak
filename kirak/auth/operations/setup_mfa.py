# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Setup MFA -- add an authenticator app for the current user (up to utils.mfa.MAX_METHODS).

Expected params:
  name -- the user's label for it, such as the phone it is on (default "Authenticator")
  code -- required when MFA is already on: a code from one of the user's authenticators, or a
          backup code. Without it, a stolen access token could add an authenticator.

Returns the canonical success envelope with
  data = { "method_id", "provisioning_uri": "otpauth://...", "backup_codes": [...] }
  backup_codes only when MFA was off (shown ONCE); adding another authenticator keeps the set.

The new authenticator does not sign in until confirmed: the caller should
1. Display the provisioning_uri as a QR code for the authenticator app.
2. Show backup_codes, when given, and ask the user to save them securely.
3. Call POST /auth/verify-mfa with the first code from the new app (and method_id).
An authenticator set up but never confirmed is replaced by the next setup.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from kirak.core.context import as_system
from kirak.core.crypto import key_id_of
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException
from kirak.monitoring.audit import emit_audit_event

from ..utils import mfa


def _account_label(caller: Dict[str, Any], issuer: str) -> str:
    """What the authenticator app shows under the issuer: the user's email, else the app's name
    alone. Never the user's id, which is internal."""
    return caller.get("email") or issuer


async def _setup_mfa(
    auth,
    model_name: str,
    params: Optional[Dict[str, Any]] = None,
    current_user: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    payload = params or {}
    caller, user_id = mfa.caller_id(payload, current_user)
    kirak = auth.kirak
    name = str(payload.get("name") or mfa.DEFAULT_METHOD_NAME).strip()[:mfa.METHOD_NAME_MAX]

    confirmed = await mfa.methods(kirak, user_id)
    if len(confirmed) >= mfa.MAX_METHODS:
        raise KirakException(f"A user can have {mfa.MAX_METHODS} authenticators; remove one first",
                             code="MFA_METHOD_LIMIT", status_code=409)
    if confirmed:
        code = str(payload.get("code") or "").strip()
        if not code:
            raise KirakException("MFA is on: send `code` from one of your authenticators, or a backup code, "
                                 "to add another", code="MFA_REQUIRED", status_code=403)
        await mfa.check_code(auth, user_id, code)

    secret = mfa.generate_totp_secret()
    token = mfa._encrypt_totp_secret(secret, user_id)
    with as_system():
        # One authenticator waits for confirmation at a time.
        await kirak.destroy(mfa.METHODS_MODEL, {"user_id": user_id, "confirmed_at__is_null": True})
        created = await kirak.create(mfa.METHODS_MODEL, {
            "user_id": user_id,
            "name": name,
            "totp_secret": token,
            "key_id": key_id_of(token),
            "last_used_step": 0,
        })
    issuer = kirak.manifest.project_name or "Kirak"
    data: Dict[str, Any] = {
        "method_id": created["data"]["id"],
        "provisioning_uri": mfa.totp_provisioning_uri(secret, _account_label(caller, issuer), issuer),
    }
    message = "Scan the QR code with your authenticator app, then verify its first code to activate it."
    if not confirmed:
        data["backup_codes"] = await mfa.replace_backup_codes(kirak, user_id)
    emit_audit_event("auth.mfa_setup_started", actor_id=str(user_id))
    return create_success_response(data=data, message=message)

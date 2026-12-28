# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Asking a person to approve a tool call (requires_confirmation), with the MCP 2026-07-28
multi round-trip request: the first call answers InputRequiredResult with an elicitation
form; the client shows it, then retries the same call with the answer and the echoed
request_state; only an accepted answer to that same call lets the tool run. The form has no
fields: Accept is the approval, Decline or Cancel refuses.

Every leg is an ordinary client request, so this works on a stateless server. Clients on an
older protocol cannot receive InputRequiredResult (their elicitation needs a stateful
session), so for them such a tool refuses to run.

request_state binds the answer to the tool, its arguments and the caller, and is signed
(HMAC with the JWT secret) with the time it was issued and a random nonce: only a form this
server issued, for this caller, answered within CONFIRMATION_TTL_SECONDS, approves. The client
still relays the person's decision; the signature stops an approval being made up without the
form, or reused by another caller.

An approval is single-use: claim() records its nonce as used (use_once), so the same accepted
answer cannot run the tool twice. If that record cannot be written, the approval is not
honoured.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from datetime import datetime, timezone
from typing import Any, Mapping, Optional, Tuple

from mcp import types

from kirak.auth.utils.token_blacklist import use_once

MULTI_ROUND_TRIP_PROTOCOL = "2026-07-28"
CONFIRM = "confirm"
STATE_PREFIX = "kirak-confirm-v2:"
MAX_ARGUMENTS_SHOWN = 500
CONFIRMATION_TTL_SECONDS = 600
NONCE_BYTES = 16
CLAIM_PREFIX = "mcp_confirm:"
# Workers' clocks may differ slightly: a state issued by another worker can look this new.
CLOCK_SKEW_SECONDS = 60
GUEST = "guest"

# How a call's confirmation went, for monitoring.
NOT_NEEDED = "not_needed"
ASKED = "asked"
ACCEPTED = "accepted"
DECLINED = "declined"
UNAVAILABLE = "unavailable"
NOT_ASKED = "not_asked"          # needed, but the call was refused first (invalid arguments)
USED = "used"                    # accepted before, and this approval was already used


def can_ask(protocol_version: Optional[str]) -> bool:
    # Protocol versions are dates (YYYY-MM-DD), so they compare as strings.
    return bool(protocol_version) and protocol_version >= MULTI_ROUND_TRIP_PROTOCOL


def caller_id(caller: Mapping[str, Any]) -> str:
    user_id = caller.get("user_id") or caller.get("id")
    return GUEST if user_id is None else str(user_id)


def _signature(secret: str, tool: str, arguments: Mapping[str, Any], caller: Mapping[str, Any],
               issued_at: int, nonce: str) -> str:
    canonical = json.dumps({"tool": tool, "arguments": arguments, "caller": caller_id(caller),
                            "issued_at": issued_at, "nonce": nonce}, sort_keys=True, default=str)
    return hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()


def state_for(tool: str, arguments: Mapping[str, Any], caller: Mapping[str, Any], secret: str,
              issued_at: Optional[int] = None) -> str:
    issued_at = int(time.time()) if issued_at is None else issued_at
    nonce = secrets.token_urlsafe(NONCE_BYTES)
    signature = _signature(secret, tool, arguments, caller, issued_at, nonce)
    return f"{STATE_PREFIX}{issued_at}.{nonce}.{signature}"


def _parts(state: Any) -> Optional[Tuple[int, str, str]]:
    """(issued_at, nonce, signature) of a state in this server's format, else None."""
    if not isinstance(state, str) or not state.startswith(STATE_PREFIX):
        return None
    issued, sep, rest = state[len(STATE_PREFIX):].partition(".")
    nonce, sep_nonce, signature = rest.partition(".")
    if not sep or not sep_nonce or not issued.isdigit():
        return None
    return int(issued), nonce, signature


def _state_valid(state: Any, tool: str, arguments: Mapping[str, Any], caller: Mapping[str, Any],
                 secret: str) -> bool:
    parts = _parts(state)
    if parts is None:
        return False
    issued, nonce, signature = parts
    age = time.time() - issued
    if age > CONFIRMATION_TTL_SECONDS or age < -CLOCK_SKEW_SECONDS:
        return False
    expected = _signature(secret, tool, arguments, caller, issued, nonce)
    return hmac.compare_digest(signature.encode("utf-8"), expected.encode("utf-8"))


async def claim(kirak: Any, state: str) -> bool:
    """Record an accepted state's nonce as used: True the first time, False after. Raises
    KirakException 503 when the store is unavailable. Only for a state decision() accepted."""
    issued, nonce, _ = _parts(state)
    expires_at = datetime.fromtimestamp(issued + CONFIRMATION_TTL_SECONDS, tz=timezone.utc)
    return await use_once(kirak, f"{CLAIM_PREFIX}{nonce}", expires_at)


def ask(tool: str, description: str, arguments: Mapping[str, Any], caller: Mapping[str, Any],
        secret: str) -> types.InputRequiredResult:
    shown = json.dumps(arguments, default=str)
    if len(shown) > MAX_ARGUMENTS_SHOWN:
        shown = shown[:MAX_ARGUMENTS_SHOWN] + "..."
    message = f"Allow '{tool}' to run? {description}\nArguments: {shown}"
    form = types.ElicitRequest(params=types.ElicitRequestFormParams(
        message=message,
        # No fields: a required checkbox kept Accept disabled until it was ticked.
        requested_schema={"type": "object", "properties": {}},
    ))
    state = state_for(tool, arguments, caller, secret)
    return types.InputRequiredResult(input_requests={CONFIRM: form}, request_state=state)


def decision(params: types.CallToolRequestParams, tool: str, arguments: Mapping[str, Any],
             caller: Mapping[str, Any], secret: str) -> Optional[bool]:
    """None when this call carries no valid answer for these arguments and this caller (ask
    again: also an expired or forged state), else whether the person accepted."""
    answer = (params.input_responses or {}).get(CONFIRM)
    if not isinstance(answer, types.ElicitResult):
        return None
    if not _state_valid(params.request_state, tool, arguments, caller, secret):
        return None
    return answer.action == "accept"

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The two signed values of a connect. The ticket is what POST .../connect hands the app; its browser
redeems it once, for 60 seconds. The state is what the provider sends back. Both come from core/oauth.py,
and their `k` field says which one a value is, so a ticket cannot be used as a state or the reverse.

The state's csrf value is also set in a cookie in the browser that started the connect. The state carries
only its SHA-256 digest, since the state is readable from the authorize URL. The callback hashes the
cookie and compares: a link an attacker started, opened in the victim's browser, has no matching cookie."""
import base64
import hashlib
import hmac
from typing import Any, Dict, Optional, Tuple

from kirak.core.exceptions import KirakException
from kirak.core.oauth import OAuthStateParams, encode_oauth_state, generate_csrf_token, verify_and_decode_oauth_state

TICKET_TTL_SECONDS = 60
STATE_COOKIE = "kirak_integration_state"
# The state itself, for a profile with auth.login_hop: the service's log-in hop does not carry it, and the app
# must send it back (Amazon SP-API).
HOP_COOKIE = "kirak_integration_hop"
STATE_COOKIE_MAX_AGE = 600
TICKET_KIND = "ticket"
STATE_KIND = "state"
_KIND = "k"
_USER = "u"
_INTEGRATION = "i"
_RETURN_TO = "r"
_CONNECT = "c"


def new_ticket(secret: str, user_id: Any, integration: str, return_to: str, connect: Dict[str, str]) -> str:
    return encode_oauth_state(secret, extra=_fields(TICKET_KIND, user_id, integration, return_to, connect),
                              ttl_seconds=TICKET_TTL_SECONDS)


def new_state(secret: str, user_id: Any, integration: str, return_to: str,
              connect: Dict[str, str]) -> Tuple[str, str]:
    """(state, csrf): the state goes to the provider, the csrf to the browser's cookie."""
    csrf = generate_csrf_token()
    digest = _csrf_digest(csrf)
    state = encode_oauth_state(secret, csrf_token=digest, extra=_fields(STATE_KIND, user_id, integration,
                                                                       return_to, connect))
    return state, csrf


def _csrf_digest(csrf: str) -> str:
    return hashlib.sha256(csrf.encode("utf-8")).hexdigest()


def _fields(kind: str, user_id: Any, integration: str, return_to: str, connect: Dict[str, str]) -> Dict[str, Any]:
    return {_KIND: kind, _USER: user_id, _INTEGRATION: integration, _RETURN_TO: return_to, _CONNECT: connect}


def read(value: str, secret: str, kind: str) -> OAuthStateParams:
    """The decoded params of a ticket or state. Any value that is not signed, expired or of this kind is
    INTEGRATION_STATE_INVALID; the message says nothing about which check failed."""
    try:
        params = verify_and_decode_oauth_state(value, secret)
    except ValueError as exc:
        raise invalid_state() from exc
    if params.extra.get(_KIND) != kind:
        raise invalid_state()
    return params


def fields(params: OAuthStateParams) -> Dict[str, Any]:
    """The integration fields of a decoded ticket or state."""
    extra = params.extra
    return {
        "user_id": extra.get(_USER),
        "integration": extra.get(_INTEGRATION),
        "return_to": extra.get(_RETURN_TO),
        "connect": extra.get(_CONNECT) or {},
    }


def invalid_state() -> KirakException:
    return KirakException("The connect link is invalid or has expired. Start the connection again.",
                          code="INTEGRATION_STATE_INVALID", status_code=400)


def pkce_challenge(verifier: str) -> str:
    """S256 challenge of a PKCE verifier (RFC 7636 section 4.2): base64url of SHA-256, no padding."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def same_cookie(cookie: Optional[str], state_digest: str) -> bool:
    """Whether the browser's cookie is the csrf value the state's digest was made from."""
    return bool(cookie) and hmac.compare_digest(_csrf_digest(cookie), state_digest)

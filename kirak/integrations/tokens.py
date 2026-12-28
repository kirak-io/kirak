# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Reading a provider's token response: where the tokens, the expiry and the granted scopes sit. A profile
names the paths (`auth.token_path`, `auth.expiry_lookup`); a field next to the access token (Slack's
authed_user block) is read from the same prefix as the token."""
import base64
import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from kirak.core.http import KIND_REJECTED, GatewayError

PROVIDER_ERROR = "INTEGRATION_PROVIDER_ERROR"


def utc_now() -> datetime:
    """Naive UTC, the form the database stores (asyncpg refuses an aware value for these columns)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


# A path step that picks a list item by a field: accounts[is_default=true].
FILTER_STEP = re.compile(r"^([A-Za-z0-9_-]+)\[([A-Za-z0-9_-]+)=([^\].\[{}]+)\]$")
SECONDS_PER_DAY = 86400
LABEL_FIELD = re.compile(r"\{([^{}]+)\}")


def label_of(data: Any, spec: Optional[str]) -> Optional[str]:
    """An account label: the value at a dotted path, or a template such as "{first_name} {last_name}". Missing
    values are left out; a label with nothing in it is None."""
    if not spec:
        return None
    if "{" not in spec:
        value = dotted(data, spec)
        return None if value is None else str(value)
    def fill(match: "re.Match[str]") -> str:
        value = dotted(data, match.group(1))
        return "" if value is None else str(value)
    text = " ".join(LABEL_FIELD.sub(fill, spec).split())
    return text or None


def _as_text(value: Any) -> str:
    """A JSON value as a filter compares it: true / false / null as JSON writes them, the rest as text."""
    if isinstance(value, bool) or value is None:
        return json.dumps(value)
    return str(value)


def _filtered(value: Any, step: "re.Match[str]") -> Any:
    """The first item of the step's list whose field equals the wanted text, or None."""
    name, key, wanted = step.groups()
    items = value.get(name) if isinstance(value, dict) else None
    if not isinstance(items, list):
        return None
    return next((item for item in items if isinstance(item, dict) and key in item
                 and _as_text(item[key]) == wanted), None)


def dotted(data: Any, path: Optional[str]) -> Any:
    """The value at a dotted path ("team.id", "0.id", "accounts[is_default=true].base_uri"), or None when any
    part is missing."""
    if not path:
        return None
    value = data
    for part in path.split("."):
        step = FILTER_STEP.match(part)
        if step:
            value = _filtered(value, step)
            if value is None:
                return None
        elif isinstance(value, dict):
            value = value.get(part)
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            return None
    return value


def sibling(token_path: str, name: str) -> str:
    """The path of a field kept with the access token: `name` at the token's level."""
    prefix, _, _ = token_path.rpartition(".")
    return f"{prefix}.{name}" if prefix else name


def split_scopes(value: Any) -> List[str]:
    """Scopes from the list or string a provider returns. Commas and spaces both separate them."""
    if isinstance(value, list):
        return [str(item) for item in value if str(item)]
    if not isinstance(value, str):
        return []
    return value.replace(",", " ").split()


@dataclass
class TokenSet:
    """What a token response gives Kirak: the credentials to encrypt, and the non-secret facts."""
    credentials: Dict[str, Any] = field(default_factory=dict)
    expires_in: Optional[int] = None
    granted_scopes: Optional[List[str]] = None
    refresh_expires_in: Optional[int] = None


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _epoch(value: Any) -> Optional[float]:
    """An expiry time as epoch seconds: a number, or an ISO 8601 time (Square's 2026-12-03T10:00:00Z). None when
    it is neither."""
    if _is_number(value):
        return float(value)
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def parse_token_response(body: Any, token_path: str, fields: Optional[Dict[str, str]] = None) -> TokenSet:
    """Read the tokens of a token response. A response with no access token is a provider error. fields are
    the profile's paths (refresh_token_path, expires_in_path, expires_at_path, scope_path) for values that are
    not next to the access token."""
    fields = fields or {}
    access = dotted(body, token_path)
    if not isinstance(access, str) or not access:
        # A provider may refuse with HTTP 200 and an error (GitHub's bad_verification_code): keep its name.
        error = body.get("error") if isinstance(body, dict) else None
        description = body.get("error_description") if isinstance(body, dict) else None
        raise GatewayError(PROVIDER_ERROR, "The token response has no access token", KIND_REJECTED,
                           details={"path": token_path, "provider_error": error if isinstance(error, str) else None},
                           reason=description if isinstance(description, str) else None)
    credentials = {
        "access_token": access,
        "refresh_token": dotted(body, fields.get("refresh_token_path") or sibling(token_path, "refresh_token")),
        "token_type": dotted(body, sibling(token_path, "token_type")) or "Bearer",
        "id_token": dotted(body, "id_token"),
    }
    expires_in = dotted(body, fields.get("expires_in_path") or sibling(token_path, "expires_in"))
    expires_at = _epoch(dotted(body, fields.get("expires_at_path")))
    if not _is_number(expires_in) and expires_at is not None:
        # A time already past (clock skew, a slow callback) is a token that has expired, not one that never
        # does: keep it positive so the next call refreshes it.
        expires_in = max(expires_at - time.time(), 1)
    scope = dotted(body, fields.get("scope_path") or sibling(token_path, "scope"))
    refresh_life = dotted(body, fields.get("refresh_expires_in_path") or sibling(token_path, "refresh_token_expires_in"))
    is_number = _is_number(expires_in)
    return TokenSet(
        credentials={key: value for key, value in credentials.items() if value is not None},
        # 0 or less means the token does not expire (Mailchimp sends 0), not that it expires now.
        expires_in=int(expires_in) if is_number and expires_in > 0 else None,
        granted_scopes=split_scopes(scope) if scope is not None else None,
        refresh_expires_in=int(refresh_life) if _is_number(refresh_life) and refresh_life > 0 else None,
    )


def refresh_expires_at(tokens: TokenSet, lifetime_days: Optional[int]) -> Optional[datetime]:
    """When the refresh token of this response lapses: the response's own lifetime, else the profile's, counted
    from now. None when the response returned no refresh token and named no lifetime, so the stored one stays."""
    if tokens.refresh_expires_in is not None:
        return expires_at_from(tokens.refresh_expires_in)
    if tokens.credentials.get("refresh_token") and lifetime_days:
        return expires_at_from(lifetime_days * SECONDS_PER_DAY)
    return None


def expires_at_from(seconds: Optional[int]) -> Optional[datetime]:
    if seconds is None:
        return None
    return utc_now() + timedelta(seconds=seconds)


def id_token_claims(token: Optional[str]) -> Dict[str, Any]:
    """The claims of an ID token. The token came straight from the provider's token endpoint over TLS, so
    its signature is not checked here (OpenID Connect core 3.1.3.7 allows this); it is never trusted for
    anything but the account id and label."""
    if not token or token.count(".") != 2:
        return {}
    payload = token.split(".")[1]
    try:
        raw = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        claims = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {}
    return claims if isinstance(claims, dict) else {}

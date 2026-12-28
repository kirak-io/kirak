# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Saving a user's own API key (key_owner user). The key is checked with the profile's verify request before it is
stored; it is then sealed like a token, and no response, log line or audit record carries it. The app's own key
(key_owner app) is read from the environment and needs no operation."""
import hashlib
from typing import Any, Dict

from kirak.core import http
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException
from kirak.monitoring.audit import emit_audit_event

from .. import store
from ..client import AppKeyAuth, CallClient, HOST_ERROR_CODE
from ..instances import api_hosts, instance
from ..limits import KEY_PER_USER, enforce
from ..provider_errors import OK, SCOPE_MISSING, TOKEN_INVALID, classify
from ..tokens import utc_now
from .connect import caller_id, check_connection_limit

MAX_KEY_CHARS = 512
MAX_LABEL_CHARS = 120
ERROR_CODE = "INTEGRATION_PROVIDER"
INVALID_KEY = "INTEGRATION_KEY_INVALID"
NOT_USER_KEY = "INTEGRATION_NOT_USER_KEY"


def mask(key: str) -> str:
    """A label that shows which key it is without showing the key: its last four characters."""
    return f"...{key[-4:]}" if len(key) > 4 else "..."


def fingerprint(key: str) -> str:
    """The account id of a key, when an instance keeps several per user. A digest, not the key."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]


def _key_from(payload: Dict[str, Any]) -> str:
    key = payload.get("api_key")
    if not isinstance(key, str) or not key.strip() or len(key.strip()) > MAX_KEY_CHARS:
        raise KirakException(f"api_key must be a non-empty string of at most {MAX_KEY_CHARS} characters",
                             code=INVALID_KEY, status_code=422)
    return key.strip()


async def verify_key(module: Any, provider: Any, key: str) -> None:
    """One call with the key to the profile's verify endpoint, when there is one. The key is refused on 401 or
    403; the provider's other refusals and a provider that cannot be reached are not the key's fault."""
    verify = provider.verify or {}
    if not verify.get("path"):
        return
    values = provider.value_sets()
    base = provider.fill(provider.base_url, values) if provider.base_url else ""
    async with http.client(timeout=provider.timeout, allowed_hosts=api_hosts(provider, values),
                           host_error_code=HOST_ERROR_CODE, transport=module.transport_for(provider),
                           base_url=base, auth=AppKeyAuth(provider, key), client_class=CallClient) as client:
        # The headers every call carries (Odoo's X-Odoo-Database, an API version), as a normal call sends them.
        response = await http.send(client, verify.get("method") or "GET", verify["path"],
                                   error_code=ERROR_CODE, headers=provider.default_headers(values),
                                   json=verify.get("body"))
    answer = classify(response, provider.effective["errors"])
    if answer.kind == OK:
        return
    if answer.kind in (TOKEN_INVALID, SCOPE_MISSING) or response.status_code in (401, 403):
        raise KirakException("The provider does not accept this key", code=INVALID_KEY, status_code=422)
    if not response.is_success:
        http.classify(response, ERROR_CODE)  # raises the gateway error for 429 and 5xx
    raise KirakException(f"The provider refused the verify request ({answer.code or 'no error name'})",
                         code="INTEGRATION_PROVIDER_ERROR", status_code=400)


async def _save_key(module: Any, model_name: Any, payload: Dict[str, Any], current_user: Any) -> Dict[str, Any]:
    user_id = caller_id(current_user)
    await enforce(module, f"key:user:{user_id}", KEY_PER_USER)
    name = payload["integration"]
    provider = instance(module, name)
    if provider.TYPE_NAME != "api_key":
        raise KirakException(f"'{name}' is an oauth2 integration; connect it instead of saving a key",
                             code=NOT_USER_KEY, status_code=400)
    if provider.key_owner != "user":
        raise KirakException(f"'{name}' takes the app's own key; users do not save keys for it",
                             code=NOT_USER_KEY, status_code=400)
    key = _key_from(payload)
    label = payload.get("label")
    if label is not None and (not isinstance(label, str) or len(label) > MAX_LABEL_CHARS):
        raise KirakException(f"label must be at most {MAX_LABEL_CHARS} characters", code=INVALID_KEY,
                             status_code=422)
    await verify_key(module, provider, key)
    account_id = fingerprint(key) if provider.multiple_accounts else ""
    rows = await store.find(module._kirak, {"integration": name, "user_id": user_id})
    existing = next((row for row in rows if row.get("account_id") == account_id), None)
    if existing is None:
        await check_connection_limit(module, provider, user_id)
    values: Dict[str, Any] = {
        "integration": name,
        "user_id": user_id,
        "account_id": account_id,
        "account_label": label or mask(key),
        "status": "active",
        "scopes": None,
        "connection_values": None,
        "expires_at": None,
        "last_error": None,
        "refreshed_at": utc_now(),
        **store.sealed({"api_key": key}, user_id, name, account_id, {}),
    }
    if existing is None:
        row_id = await store.save(module._kirak, None, {**values, "version": 1})
        outcome = "saved"
    else:
        row_id = existing["id"]
        values["version"] = int(existing.get("version") or 0) + 1
        await store.save(module._kirak, row_id, values)
        outcome = "replaced"
    emit_audit_event("integrations.key_saved", actor_id=str(user_id),
                     metadata={"integration": name, "connection_id": row_id, "outcome": outcome})
    return create_success_response(data={"integration": name, "connection_id": row_id,
                                         "account_label": values["account_label"], "status": outcome})

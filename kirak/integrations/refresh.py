# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Refreshing a connection's access token. Only one worker refreshes a connection at a time: the coroutines of
one process queue behind a lock, and across workers a lease in the row, claimed with one conditional update,
decides which one calls the provider. A provider that rotates refresh tokens never sees an old one twice.

Failures: a refusal the provider names with an `error` (invalid_grant, GitHub's bad_refresh_token, ...),
whatever the HTTP status, or a 401, ends in `needs_reauth`; a 429, a 5xx, a timeout or a temporary error
(temporarily_unavailable, server_error) keeps the connection and raises a retryable error.
"""
import asyncio
import time
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

import httpx

from kirak.core import crypto, http
from kirak.core.exceptions import KirakException
from kirak.core.provider_check import provider_error_code
from kirak.monitoring.audit import emit_audit_event

from . import store
from .instances import token_still_works
from .operations.connect import expiry_lookup
from .tokens import PROVIDER_ERROR, dotted, expires_at_from, parse_token_response, refresh_expires_at, utc_now

LEASE_SECONDS = 20
NEAR_EXPIRY_SECONDS = 60
WAIT_STEP_SECONDS = 0.25
WAIT_MAX_SECONDS = 20
WRITE_ATTEMPTS = 3
EPOCH = datetime(1970, 1, 1)
NEEDS_REAUTH = "INTEGRATION_NEEDS_REAUTH"
UNAVAILABLE = "INTEGRATION_PROVIDER_UNAVAILABLE"
# RFC 6749's temporarily_unavailable and server_error, and slow_down (RFC 8628), are worth trying again.
TEMPORARY_ERRORS = frozenset({"temporarily_unavailable", "server_error", "slow_down"})


def needs_reauth() -> KirakException:
    return KirakException("This connection must be made again: the provider no longer accepts its grant. "
                          "Start a new connect for the user.", code=NEEDS_REAUTH, status_code=409)


def unavailable() -> KirakException:
    return KirakException("The provider could not refresh the connection now. Try again shortly.",
                          code=UNAVAILABLE, status_code=502)


async def current(module: Any, row_id: Any) -> Dict[str, Any]:
    rows = await store.find(module._kirak, {"id": row_id})
    if not rows:
        raise KirakException("The connection no longer exists", code="INTEGRATION_CONNECTION_NOT_FOUND",
                             status_code=404)
    return rows[0]


def current_key_id() -> str:
    """The id of the key that encrypts new values: the first key of the keyring."""
    return crypto.key_ids()[0]


async def ensure_readable(module: Any, provider: Any, row: Dict[str, Any]) -> None:
    """The row's credentials decrypt. A row whose key is in the keyring but whose credentials do not decrypt was
    altered (its sealed fields edited, or the credentials copied from another row): the connection needs
    reauthorization, instead of a 500 on every call. A key missing from the keyring stays the operator's
    error (ENCRYPTION_KEY_UNKNOWN, 500): connecting again would not fix it."""
    try:
        store.read_credentials(row)
    except KirakException as exc:
        if exc.code != crypto.KEY_UNKNOWN or not crypto.key_known(row.get("credentials") or ""):
            raise
        module.logger.warning("integration %s: connection %s has credentials that do not match the row (edited or "
                              "moved); it must be connected again", provider.name, row.get("id"))
        await mark_needs_reauth(module, provider, row, "credentials_unreadable")
        raise needs_reauth() from exc


async def rekey_if_stale(module: Any, row: Dict[str, Any]) -> Dict[str, Any]:
    """Lazy rotation: a row sealed with a key that is no longer first is re-sealed with the current key on its
    next use. The write checks the version, so a concurrent refresh is not overwritten."""
    if row.get("key_id") == current_key_id():
        return row
    credentials = store.read_credentials(row)
    sealed = store.sealed(credentials, row["user_id"], row["integration"], row.get("account_id") or "",
                          row.get("connection_values") or {})
    changed = await store.update_where(module._kirak, {"id": row["id"], "version": row["version"]},
                                       {**sealed, "version": row["version"] + 1})
    return await current(module, row["id"]) if changed else row


def is_due(row: Dict[str, Any]) -> bool:
    """Whether the access token expires within the near-expiry window. No expiry means it never expires."""
    expires = row.get("expires_at")
    return expires is not None and expires - utc_now() < timedelta(seconds=NEAR_EXPIRY_SECONDS)


def refreshable(provider: Any, row: Dict[str, Any]) -> bool:
    """Whether a new token can be had without the user: a refresh token, or the app's client credentials."""
    return bool(getattr(provider, "app_grant", False)) or bool(store.read_credentials(row).get("refresh_token"))


async def ensure_fresh(module: Any, provider: Any, row: Dict[str, Any]) -> Dict[str, Any]:
    """The row to send with: refreshed first when the token is near expiry (proactive refresh). A connection
    that needs reauthorization, or whose token expired with no refresh token, is refused."""
    if row.get("status") != "active":
        raise needs_reauth()
    if not is_due(row):
        return row
    if not refreshable(provider, row):
        await mark_needs_reauth(module, provider, row, "expired")
        raise needs_reauth()
    return await _single_flight(module, provider, row["id"], row["version"])


async def after_unauthorized(module: Any, provider: Any, row_id: Any, version_used: int,
                             reason: str = "unauthorized", named: bool = False) -> Optional[Dict[str, Any]]:
    """The row to retry with after the provider said the token is no longer good (a 401, or a name the profile
    lists, such as Slack's token_revoked). If another worker refreshed since the request read the row, its
    token is used; otherwise the token is refreshed. A connection with no refresh token needs reauthorization
    (reason recorded) -- unless the refusal was a plain 401 and the profile's verify request still accepts the
    token: then None, the call returns its 401 and the connection stays."""
    row = await current(module, row_id)
    if row.get("status") != "active":
        raise needs_reauth()
    if row["version"] != version_used:
        return row
    if not refreshable(provider, row):
        if not named and await token_still_works(provider, row):
            return None
        await mark_needs_reauth(module, provider, row, reason)
        raise needs_reauth()
    return await _single_flight(module, provider, row_id, row["version"])


async def _single_flight(module: Any, provider: Any, row_id: Any, version_seen: int) -> Dict[str, Any]:
    async with module.refresh_lock(row_id):
        row = await current(module, row_id)
        if row["version"] != version_seen:
            return row
        deadline = time.monotonic() + WAIT_MAX_SECONDS
        while True:
            if await _claim(module, row_id, version_seen):
                return await _owner_refresh(module, provider, row)
            if time.monotonic() > deadline:
                raise unavailable()
            await asyncio.sleep(WAIT_STEP_SECONDS)
            row = await current(module, row_id)
            if row["version"] != version_seen:
                return row


async def _claim(module: Any, row_id: Any, version_seen: int) -> bool:
    """Take the lease: free (or expired) and the version still seen. One conditional update decides it."""
    now = utc_now()
    claimed = await store.update_where(
        module._kirak,
        {"id": row_id, "version": version_seen, "refresh_lease_until__lt": now},
        {"refresh_lease_until": now + timedelta(seconds=LEASE_SECONDS)},
    )
    return claimed == 1


async def _release(module: Any, row: Dict[str, Any]) -> None:
    await store.update_where(module._kirak, {"id": row["id"]}, {"refresh_lease_until": EPOCH})


async def _owner_refresh(module: Any, provider: Any, row: Dict[str, Any]) -> Dict[str, Any]:
    """The refresh this worker won the lease for: one request to the provider, then one write."""
    credentials = store.read_credentials(row)
    values = provider.value_sets(connection=row.get("connection_values") or {})
    try:
        response = await provider.refresh_request(credentials.get("refresh_token") or "", values)
    except KirakException:
        await _release(module, row)
        raise
    error = provider_error_code(response)
    if response.is_success and not _names_an_error(response):
        if _has_access_token(response, provider.token_path):
            return await _store_tokens(module, provider, row, credentials, response, values)
        error = "no_access_token"
    elif _is_temporary(response.status_code, error):
        await _release(module, row)
        await _audit_failure(module, provider, row, error or f"http_{response.status_code}")
        raise unavailable()
    elif response.status_code == 401 or error:
        await mark_needs_reauth(module, provider, row, error or f"http_{response.status_code}")
        raise needs_reauth()
    await _release(module, row)
    await _audit_failure(module, provider, row, error or f"http_{response.status_code}")
    raise KirakException("The provider refused the refresh", code=PROVIDER_ERROR, status_code=400)


def _json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _names_an_error(response: httpx.Response) -> bool:
    """A token response with an `error` field. RFC 6749 sends it with a 400, but some providers (GitHub) answer
    a refused refresh with HTTP 200."""
    body = _json(response)
    return isinstance(body, dict) and bool(body.get("error"))


def _has_access_token(response: httpx.Response, token_path: str) -> bool:
    access = dotted(_json(response), token_path)
    return isinstance(access, str) and bool(access)


def _is_temporary(status: int, error: Optional[str]) -> bool:
    """Worth trying again later: a 429, a 5xx, or an error the provider names as temporary. Any other named
    refusal is final, whatever the provider calls it, so the user is asked to connect again instead of every
    call repeating a refresh that cannot succeed."""
    return status == 429 or status >= 500 or error in TEMPORARY_ERRORS


async def _store_tokens(module: Any, provider: Any, row: Dict[str, Any], old: Dict[str, Any],
                        response: httpx.Response, values: Dict[str, Any]) -> Dict[str, Any]:
    body = response.json()
    tokens = parse_token_response(body, provider.token_path, provider.token_fields)
    credentials = {**old, **tokens.credentials}  # a provider that omits refresh_token keeps the stored one
    expires_in = tokens.expires_in
    if expires_in is None and provider.expiry_lookup:
        expires_in = await expiry_lookup(provider, credentials["access_token"], values)
    data = {
        "status": "active",
        "expires_at": expires_at_from(expires_in),
        "last_error": None,
        "refreshed_at": utc_now(),
        "refresh_lease_until": EPOCH,
        "version": row["version"] + 1,
        **store.sealed(credentials, row["user_id"], row["integration"], row.get("account_id") or "",
                       row.get("connection_values") or {}),
    }
    if tokens.granted_scopes is not None:
        data["scopes"] = " ".join(tokens.granted_scopes)
    # A response that returns a refresh token (or names its lifetime) restarts the clock; otherwise it stands.
    refresh_expires = refresh_expires_at(tokens, provider.refresh_lifetime_days)
    if refresh_expires is not None:
        data["refresh_expires_at"] = refresh_expires
    await _write_tokens(module, provider, row, data)
    return await current(module, row["id"])


async def _write_tokens(module: Any, provider: Any, row: Dict[str, Any], data: Dict[str, Any]) -> None:
    """The refreshed tokens are saved or the connection is marked for reauthorization. A rotating provider has
    already spent the old refresh token, so a lost write is the one case where the old row cannot be used."""
    for attempt in range(WRITE_ATTEMPTS):
        try:
            changed = await store.update_where(module._kirak, {"id": row["id"], "version": row["version"]}, data)
        except Exception as exc:
            module.logger.warning("integration %s: saving refreshed tokens failed (attempt %d): %s",
                                  provider.name, attempt + 1, type(exc).__name__)
            continue
        if changed == 1:
            return
        break
    module.logger.error("integration %s: refreshed tokens could not be saved; the connection needs to be made again",
                        provider.name)
    await mark_needs_reauth(module, provider, row, "write_failed")
    raise needs_reauth()


async def mark_needs_reauth(module: Any, provider: Any, row: Dict[str, Any], reason: str) -> None:
    """The connection cannot be used until the user connects again. Audit event and hook; no token in either."""
    await store.update_where(module._kirak, {"id": row["id"]}, {
        "status": "needs_reauth", "last_error": reason[:64], "refresh_lease_until": EPOCH,
    })
    emit_audit_event("integrations.needs_reauth", actor_id=str(row["user_id"]),
                     metadata={"integration": provider.name, "connection_id": row["id"], "reason": reason[:64]})
    payload: Dict[str, Any] = {"integration": provider.name, "connection_id": row["id"],
                               "user_id": row["user_id"], "reason": reason[:64]}
    await module.run_hooks(module.model_name, "after_reauth_needed", payload, None)


async def _audit_failure(module: Any, provider: Any, row: Dict[str, Any], reason: str) -> None:
    emit_audit_event("integrations.refresh_failed", actor_id=str(row["user_id"]),
                     metadata={"integration": provider.name, "connection_id": row["id"], "reason": reason[:64]})


def optional_row(rows: list) -> Optional[Dict[str, Any]]:
    return rows[0] if rows else None

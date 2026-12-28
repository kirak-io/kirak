# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Listing what a user has, and disconnecting. Listings never show a token or a key: a connection is described
by its integration, account label, status, scopes and expiry."""
from datetime import datetime
from typing import Any, Dict, List

from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException
from kirak.core.utils.serializer import datetime_text
from kirak.monitoring.audit import emit_audit_event

from .. import store
from ..instances import oauth_provider, instance
from ..limits import DISCONNECT_PER_USER, enforce
from ..tokens import split_scopes, utc_now

SITE_NOT_FOUND = "INTEGRATION_SITE_NOT_FOUND"
CONNECTION_BUSY = "INTEGRATION_CONNECTION_BUSY"
from .connect import caller_id, connection_limit_reached, max_connections

SYSTEM_ACTOR = "system"  # disconnect_all runs for the app (deleting a user), not for a caller


def _as_text(value: Any) -> Any:
    """A datetime as text, which JSON can carry."""
    return datetime_text(value) if isinstance(value, datetime) else value


def _lapsed(value: Any, now: Any) -> bool:
    return value is not None and value < now


def _status(row: Dict[str, Any]) -> Any:
    """The stored status, or needs_reauth for an active connection that can no longer get a working token: its
    access token has expired and so has its refresh token (reported, the refresh is still tried)."""
    now = utc_now()
    if row.get("status") == "active" and _lapsed(row.get("refresh_expires_at"), now) and _lapsed(
            row.get("expires_at"), now):
        return "needs_reauth"
    return row.get("status")


def describe(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": row.get("id"),
        "integration": row.get("integration"),
        "account_label": row.get("account_label"),
        "status": _status(row),
        "scopes": split_scopes(row.get("scopes") or ""),
        "expires_at": _as_text(row.get("expires_at")),
        "refresh_expires_at": _as_text(row.get("refresh_expires_at")),
        "site": row.get("site_id"),
        "sites": [{"id": site.get("id"), "label": site.get("label")} for site in row.get("sites") or []],
        "created_at": _as_text(row.get("created_at")),
    }


async def _list_integrations(module: Any, model_name: Any, payload: Dict[str, Any], current_user: Any) -> Dict[str, Any]:
    user_id = caller_id(current_user)
    rows = await store.find(module._kirak, {"user_id": user_id})
    connected = {row["integration"] for row in rows}
    items: List[Dict[str, Any]] = []
    for name in module.instance_names:
        provider = instance(module, name)
        item = {
            "name": name,
            "type": provider.TYPE_NAME,
            "profile": provider.profile,
            "connected": name in connected,
        }
        cap = max_connections(provider)
        if cap is not None:
            # Whether this user's new connection would be refused; the other users' count is not shown.
            item.update(max_connections=cap, limit_reached=await connection_limit_reached(module, provider, user_id))
        items.append(item)
    return create_success_response(data={"integrations": items})


async def _list_connections(module: Any, model_name: Any, payload: Dict[str, Any], current_user: Any) -> Dict[str, Any]:
    user_id = caller_id(current_user)
    rows = await store.find(module._kirak, {"user_id": user_id})
    return create_success_response(data={"connections": [describe(row) for row in rows]})


async def _disconnect(module: Any, model_name: Any, payload: Dict[str, Any], current_user: Any) -> Dict[str, Any]:
    user_id = caller_id(current_user)
    await enforce(module, f"disconnect:user:{user_id}", DISCONNECT_PER_USER)
    name = payload["integration"]
    provider = instance(module, name)
    rows = await store.find(module._kirak, {"id": payload["connection_id"], "user_id": user_id,
                                            "integration": name})
    if not rows:
        raise KirakException("No such connection for this user", code="INTEGRATION_CONNECTION_NOT_FOUND",
                             status_code=404)
    await remove(module, provider, rows[0])
    emit_audit_event(_removal_event(provider), actor_id=str(user_id),
                     metadata={"integration": name, "connection_id": rows[0]["id"]})
    return create_success_response(data={"integration": name, "connection_id": rows[0]["id"], "deleted": True})


def _label_for(provider: Any, row: Dict[str, Any], values: Dict[str, Any]) -> Any:
    """The account label after a site change: the new site's value when the profile labels the account with a
    connection value (Jira's site_name), else the label as it was."""
    account = provider.effective.get("account") or {}
    key = account.get("label")
    if account.get("from") == "connection" and isinstance(key, str) and key in values:
        return values[key]
    return row.get("account_label")


async def _set_site(module: Any, model_name: Any, payload: Dict[str, Any], current_user: Any) -> Dict[str, Any]:
    """Make another of the connection's sites the active one. Its values replace the site values in
    connection_values, so the credentials are sealed again (they are bound to those values); the row's version
    guards against a refresh writing at the same time. The account id stays the one saved at connect."""
    user_id = caller_id(current_user)
    name = payload["integration"]
    provider = instance(module, name)
    rows = await store.find(module._kirak, {"id": payload["connection_id"], "user_id": user_id,
                                            "integration": name})
    if not rows:
        raise KirakException("No such connection for this user", code="INTEGRATION_CONNECTION_NOT_FOUND",
                             status_code=404)
    row = rows[0]
    sites = row.get("sites") or []
    site = next((entry for entry in sites if entry.get("id") == str(payload.get("site"))), None)
    if site is None:
        raise KirakException("No such site for this connection", code=SITE_NOT_FOUND, status_code=404,
                             details={"sites": [entry.get("id") for entry in sites]})
    values = {**(row.get("connection_values") or {}), **(site.get("values") or {})}
    credentials = store.read_credentials(row)
    data = {
        "site_id": site["id"],
        "connection_values": values,
        "account_label": _label_for(provider, row, values),
        "version": int(row.get("version") or 0) + 1,
        **store.sealed(credentials, row["user_id"], row["integration"], row.get("account_id") or "", values),
    }
    if await store.update_where(module._kirak, {"id": row["id"], "version": row.get("version")}, data) != 1:
        raise KirakException("The connection changed meanwhile; try again", code=CONNECTION_BUSY, status_code=409)
    emit_audit_event("integrations.site_changed", actor_id=str(user_id),
                     metadata={"integration": name, "connection_id": row["id"], "site": site["id"]})
    saved = await store.find(module._kirak, {"id": row["id"]})
    return create_success_response(data=describe(saved[0]))


def _removal_event(provider: Any) -> str:
    """A saved key is removed; anything else (an OAuth connection, or a row of an instance kirak.json no longer
    declares) is disconnected."""
    return "integrations.key_removed" if getattr(provider, "TYPE_NAME", None) == "api_key" else "integrations.disconnected"


async def remove(module: Any, provider: Any, row: Dict[str, Any]) -> None:
    """Revoke the connection at the provider when the profile has a revoke endpoint, then delete the row.
    The revoke is best effort: a provider that cannot be reached must not keep the user connected in Kirak.
    provider is None for a row whose instance is no longer configured."""
    if provider is not None and getattr(provider, "revoke_url", None):
        await _revoke(module, provider, row)
    await store.remove(module._kirak, row["id"])


async def _revoke(module: Any, provider: Any, row: Dict[str, Any]) -> None:
    try:
        credentials = store.read_credentials(row)
    except KirakException as exc:
        module.logger.warning("integration %s: the connection could not be read to revoke it: %s",
                              provider.name, exc.code)
        return
    refresh = credentials.get("refresh_token")
    wanted = (getattr(provider, "revoke_spec", None) or {}).get("token")
    if wanted == "access" or not refresh:
        token, hint = credentials.get("access_token"), "access_token"
    else:
        token, hint = refresh, "refresh_token"
    if not token:
        return
    try:
        await provider.revoke(token, hint, provider.value_sets(connection=row.get("connection_values") or {}))
    except Exception as exc:
        # Logged by type only: the exception text can carry the provider's URL or body.
        module.logger.warning("integration %s: revoke at the provider failed (%s); the connection is deleted anyway",
                              provider.name, type(exc).__name__)


async def disconnect_all(module: Any, user_id: Any) -> int:
    """Revoke and delete every connection of a user. Call it before deleting the user; the module's table
    cannot cascade on the users table. Runs as the system, so it does not check the caller."""
    rows = await store.find(module._kirak, {"user_id": user_id})
    for row in rows:
        # A row of an instance that kirak.json no longer declares is deleted without a revoke.
        provider = instance(module, row["integration"]) if row["integration"] in module.instance_names else None
        await remove(module, provider, row)
        emit_audit_event(_removal_event(provider), actor_id=SYSTEM_ACTOR, metadata={
            "integration": row["integration"], "connection_id": row["id"], "user_id": str(user_id)})
    return len(rows)

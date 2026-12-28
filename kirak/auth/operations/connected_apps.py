# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The apps a user connected to the MCP servers with OAuth: list them, disconnect one."""
from __future__ import annotations

from typing import Any, Dict, Optional

from kirak.core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import AuthenticationError, NotFoundError
from kirak.monitoring.audit import emit_audit_event
from ..utils.connected_apps import GRANTS_MODEL, MAX_CONNECTIONS, end_connected_apps, live_connections
from ..utils.datetime import make_timezone_aware
from ..utils.validation import id_value


def _caller_id(params: Optional[Dict[str, Any]]) -> Any:
    """The signed-in user the route (or an MCP tool) passed as _kirak_caller."""
    user_id = ((params or {}).get("_kirak_caller") or {}).get("user_id")
    if not user_id:
        raise AuthenticationError("JWT authentication required")
    return user_id


def _iso(value: Any) -> Optional[str]:
    parsed = make_timezone_aware(value)
    return parsed.isoformat() if parsed else None


async def _list_connected_apps(auth, model_name: str, params: Optional[Dict[str, Any]] = None,
                               current_user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    user_id = _caller_id(params)
    live = await live_connections(auth, user_id)
    with as_system():
        result = await auth.kirak.fetch(GRANTS_MODEL, {"user_id": user_id}, order_by="created_at", order="DESC",
                                        limit=MAX_CONNECTIONS)
    apps = [{
        "id": row["id"],
        "client_name": row["client_name"],
        "client_uri": row.get("client_uri"),
        "client_id": row["client_id"],
        "server": row["server"],
        "scope": row["scope"],
        "created_at": _iso(row.get("created_at")),
        "last_used_at": _iso(row.get("last_used_at")),
    } for row in result.get("data") or [] if row["family_id"] in live]
    return create_success_response(data=apps, message=f"{len(apps)} connected app(s) found")


async def _revoke_connected_app(auth, model_name: str, params: Optional[Dict[str, Any]] = None,
                                current_user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    user_id = _caller_id(params)
    app_id = id_value((params or {}).get("id"), "id")
    with as_system():
        rows = (await auth.kirak.fetch(GRANTS_MODEL, {"id": app_id, "user_id": user_id}, limit=1)).get("data")
    if not rows:
        raise NotFoundError("Connected app not found")
    await end_connected_apps(auth, user_id, rows[0]["family_id"])
    emit_audit_event("auth.oauth.disconnected", actor_id=str(user_id),
                     metadata={"grant_id": rows[0]["family_id"], "client_id": rows[0]["client_id"],
                               "server": rows[0]["server"]})
    return create_success_response(data={"id": rows[0]["id"]}, message="App disconnected")

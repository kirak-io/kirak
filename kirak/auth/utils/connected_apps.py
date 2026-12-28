# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
A user's connected apps: the OAuth clients they let use an MCP server (kirak/auth/oauth_server).

A connection is an auth_oauth_grants row and its refresh tokens: auth_tokens rows of type
oauth_refresh with the same family_id, which is the connection's id here. The tokens decide whether it is alive: the
MCP server looks for a live one on every request, so deleting them ends the connection at
once, also from an auth service that runs apart from the MCP servers.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Iterator, Optional, Set, Tuple

from kirak.core.context import as_system

TOKENS_MODEL = "auth_tokens"
GRANTS_MODEL = "auth_oauth_grants"
OAUTH_REFRESH = "oauth_refresh"
# Connections read per user
MAX_CONNECTIONS = 1000


def utc_now() -> datetime:
    """The current time as the database columns hold it: UTC without a time zone."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def connection_rows(user_id: Any, grant_id: Optional[str] = None) -> Iterator[Tuple[str, Dict[str, Any]]]:
    """(model, where) of the rows that make up a user's connections, or one of them; the tokens
    first, as they are what gives access."""
    tokens = {"user_id": user_id, "token_type": OAUTH_REFRESH}
    grants = {"user_id": user_id}
    if grant_id is not None:
        tokens["family_id"] = grant_id
        grants["family_id"] = grant_id
    yield TOKENS_MODEL, tokens
    yield GRANTS_MODEL, grants


async def end_connected_apps(auth: Any, user_id: Any, grant_id: Optional[str] = None) -> None:
    """End every connection of the user, or the one named."""
    with as_system():
        for model, where in connection_rows(user_id, grant_id):
            await auth.kirak.destroy(model, where)


def _live(where: Dict[str, Any]) -> Dict[str, Any]:
    return {**where, "token_type": OAUTH_REFRESH, "rotated_at__is_null": True, "expires_at__gt": utc_now()}


async def connection_is_live(auth: Any, user_id: Any, grant_id: str) -> bool:
    with as_system():
        result = await auth.kirak.fetch(TOKENS_MODEL, _live({"family_id": grant_id, "user_id": user_id}), limit=1)
    return bool(result.get("data"))


async def live_connections(auth: Any, user_id: Any) -> Set[str]:
    """The grant ids of the user's live connections."""
    with as_system():
        result = await auth.kirak.fetch(TOKENS_MODEL, _live({"user_id": user_id}), limit=MAX_CONNECTIONS)
    return {str(row["family_id"]) for row in result.get("data") or []}

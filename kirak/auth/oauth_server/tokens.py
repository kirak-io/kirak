# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
OAuth tokens: an access token for one MCP server, and the refresh token that renews it.

The access token is a JWT naming the user, the connection (grant) and the MCP server it is for
(aud), never a role: the user is read on every request, so a role change or a deactivated
account counts at once, and so does a connection that was ended.

The refresh token is random and stored hashed in auth_tokens, in the connection's family.
Each use replaces it. One used again after auth.refresh_token_reuse_interval_seconds was
copied, so the connection ends.
"""
from __future__ import annotations

import hashlib
import os
import secrets
import uuid
from datetime import timedelta
from typing import Any, Dict, Optional

import jwt

from kirak.auth.operations.get_current_user import caller_for_user
from kirak.auth.operations.refresh_token import _rotate
from kirak.auth.utils.connected_apps import (
    GRANTS_MODEL, MAX_CONNECTIONS, OAUTH_REFRESH, TOKENS_MODEL, connection_is_live, end_connected_apps,
    live_connections, utc_now,
)
from kirak.auth.utils.datetime import make_timezone_aware
from kirak.auth.utils.jwt import now_in_milliseconds, verify_signature
from kirak.core.context import as_system
from kirak.core.exceptions import AuthenticationError, KirakException, NotFoundError
from kirak.core.utils.db_conn import transaction
from kirak.monitoring.audit import emit_audit_event

from . import clients
from .protocol import ACCESS_DENIED, INVALID_GRANT, OAuthError, Resource

OAUTH_ACCESS = "oauth_access"
REFRESH_PREFIX = "kirak_rt_"
# A connection younger than this may still be getting its first token.
NEW_GRANT_AGE = timedelta(minutes=5)

_NO_LONGER_VALID = "The refresh token is invalid, expired or was already used. Connect the app again."


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def allowed_user(auth: Any, user_id: Any, resource: Resource) -> Dict[str, Any]:
    """The user as they are now; OAuthError when they may not use this MCP server."""
    try:
        user = await caller_for_user(auth, user_id)
    except KirakException as exc:
        raise OAuthError(ACCESS_DENIED, exc.message) from exc
    refusal = resource.refusal(user)
    if refusal:
        raise OAuthError(ACCESS_DENIED, refusal)
    return user


class TokenIssuer:
    """Makes, renews and ends the tokens of the app's connections."""

    def __init__(self, auth: Any, issuer: str, access_minutes: int, refresh_days: int):
        self._auth = auth
        self._issuer = issuer
        self._access_seconds = access_minutes * 60
        self._refresh_lifetime = timedelta(days=refresh_days)

    def _access_token(self, user_id: Any, grant_id: str, client_id: str, resource: Resource) -> str:
        issued_at = now_in_milliseconds()
        payload = {
            "iss": self._issuer,
            "sub": str(user_id),
            "aud": resource.url,
            "scope": resource.scope,
            "client_id": client_id,
            "grant_id": grant_id,
            "jti": str(uuid.uuid4()),
            "iat": issued_at,
            "exp": issued_at + self._access_seconds,
            "type": OAUTH_ACCESS,
        }
        return jwt.encode(payload, os.environ["KIRAK_AUTH_JWT_SECRET_KEY"],
                          algorithm=self._auth.config.jwt_algorithm)

    def _refresh_row(self, user_id: Any, grant_id: str, token: str) -> Dict[str, Any]:
        return {"user_id": user_id, "token_hash": _hash(token), "token_type": OAUTH_REFRESH,
                "family_id": grant_id, "expires_at": utc_now() + self._refresh_lifetime}

    def _answer(self, user_id: Any, grant_id: str, client_id: str, resource: Resource,
                refresh_token: str) -> Dict[str, Any]:
        return {
            "access_token": self._access_token(user_id, grant_id, client_id, resource),
            "token_type": "Bearer",
            "expires_in": self._access_seconds,
            "refresh_token": refresh_token,
            "scope": resource.scope,
        }

    async def connect(self, grant_id: str, user_id: Any, client: Dict[str, Any], resource: Resource) -> Dict[str, Any]:
        """The first tokens of a connection the user approved."""
        auth = self._auth
        user = await allowed_user(auth, user_id, resource)
        await self._delete_ended(user["id"])
        refresh_token = REFRESH_PREFIX + secrets.token_urlsafe(48)
        with as_system():
            await auth.kirak.create(GRANTS_MODEL, {
                "family_id": grant_id, "user_id": user["id"], "client_id": client["id"], "client_name": client["name"],
                "client_uri": client.get("uri"), "server": resource.name, "scope": resource.scope,
                "last_used_at": utc_now(),
            })
            await auth.kirak.create(TOKENS_MODEL, self._refresh_row(user["id"], grant_id, refresh_token))
        await clients.mark_used(auth.kirak, client["id"])
        emit_audit_event("auth.oauth.connected", actor_id=str(user["id"]),
                         metadata={"grant_id": grant_id, "client_id": client["id"], "server": resource.name})
        return self._answer(user["id"], grant_id, client["id"], resource, refresh_token)

    async def _delete_ended(self, user_id: Any) -> None:
        """Delete the user's grants whose tokens are gone (signed out everywhere, or expired)."""
        live = await live_connections(self._auth, user_id)
        with as_system():
            rows = (await self._auth.kirak.fetch(GRANTS_MODEL, {
                "user_id": user_id, "created_at__lt": utc_now() - NEW_GRANT_AGE,
            }, limit=MAX_CONNECTIONS)).get("data") or []
        for row in rows:
            if row["family_id"] not in live:
                await end_connected_apps(self._auth, user_id, row["family_id"])

    async def _refresh_record(self, token: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(token, str) or not token.startswith(REFRESH_PREFIX):
            return None
        with as_system():
            rows = (await self._auth.kirak.fetch(TOKENS_MODEL, {
                "token_hash": _hash(token), "token_type": OAUTH_REFRESH,
            }, limit=1)).get("data")
        return rows[0] if rows else None

    async def _grant(self, grant_id: str) -> Optional[Dict[str, Any]]:
        with as_system():
            rows = (await self._auth.kirak.fetch(GRANTS_MODEL, {"family_id": grant_id}, limit=1)).get("data")
        return rows[0] if rows else None

    def _is_expired(self, record: Dict[str, Any]) -> bool:
        return make_timezone_aware(record["expires_at"]) <= make_timezone_aware(utc_now())

    def _was_copied(self, record: Dict[str, Any]) -> bool:
        """Used after it was replaced, and not as the retry of a request whose answer was lost."""
        rotated_at = make_timezone_aware(record.get("rotated_at"))
        retry_window = timedelta(seconds=self._auth.config.refresh_token_reuse_interval_seconds)
        return rotated_at is not None and make_timezone_aware(utc_now()) - rotated_at > retry_window

    async def refresh(self, token: Any, client_id: str, resources: Dict[str, Resource],
                      requested_resource: Optional[Resource]) -> Dict[str, Any]:
        auth = self._auth
        record = await self._refresh_record(token)
        grant = await self._grant(record["family_id"]) if record else None
        if record is None or grant is None or grant["client_id"] != client_id or self._is_expired(record):
            raise OAuthError(INVALID_GRANT, _NO_LONGER_VALID)
        grant_id, user_id = grant["family_id"], grant["user_id"]
        if self._was_copied(record):
            await end_connected_apps(auth, user_id, grant_id)
            emit_audit_event("auth.oauth.refresh_reuse_detected", actor_id=str(user_id),
                             metadata={"grant_id": grant_id, "client_id": client_id})
            raise OAuthError(INVALID_GRANT, _NO_LONGER_VALID)
        resource = resources.get(grant["server"])
        if resource is None or requested_resource not in (None, resource):
            raise OAuthError(INVALID_GRANT, "This connection is not for that MCP server")
        try:
            await allowed_user(auth, user_id, resource)
        except OAuthError as exc:
            raise OAuthError(INVALID_GRANT, exc.description) from exc

        new_token = REFRESH_PREFIX + secrets.token_urlsafe(48)
        row = self._refresh_row(user_id, grant_id, new_token)
        if auth.kirak.db.dialect.supports_transactions:
            async with transaction(auth.kirak.db):
                await _rotate(auth, record["id"], row)
        else:
            # As for a session (refresh_token.py): marked first, so a failure leaves one usable token.
            await _rotate(auth, record["id"], row, mark_first=True)
        with as_system():
            await auth.kirak.update(GRANTS_MODEL, {"family_id": grant_id}, {"last_used_at": utc_now()})
            await auth.kirak.destroy(TOKENS_MODEL, {
                "family_id": grant_id, "token_type": OAUTH_REFRESH, "expires_at__lt": utc_now()})
        return self._answer(user_id, grant_id, client_id, resource, new_token)

    async def revoke(self, token: Any, client_id: Optional[str], resources: Dict[str, Resource]) -> None:
        """End the connection a token belongs to. An unknown token is not an error (RFC 7009)."""
        record = await self._refresh_record(token)
        grant_id = record["family_id"] if record else self._grant_of_access_token(token, resources)
        grant = await self._grant(grant_id) if grant_id else None
        if grant is None or (client_id and grant["client_id"] != client_id):
            return
        await end_connected_apps(self._auth, grant["user_id"], grant["family_id"])
        emit_audit_event("auth.oauth.disconnected", actor_id=str(grant["user_id"]),
                         metadata={"grant_id": grant["family_id"], "client_id": grant["client_id"],
                                   "server": grant["server"]})

    def _grant_of_access_token(self, token: Any, resources: Dict[str, Resource]) -> Optional[str]:
        for resource in resources.values():
            claims = _claims(token, resource.url)
            if claims is not None:
                return claims["grant_id"]
        return None


def _claims(token: Any, audience: str) -> Optional[Dict[str, Any]]:
    """A valid access token's claims, or None."""
    if not isinstance(token, str):
        return None
    try:
        claims = verify_signature(token, "access", audience=audience)
    except jwt.InvalidTokenError:
        return None
    return claims if claims.get("type") == OAUTH_ACCESS else None


class TokenReader:
    """Who an access token is, on one MCP server's requests (OAUTH_TOKENS_STATE_KEY)."""

    def __init__(self, auth: Any, resource: Resource):
        self._auth = auth
        self._resource = resource

    @staticmethod
    def is_oauth_token(token: str) -> bool:
        """Whether it claims to be one of these tokens; caller() is what checks it."""
        try:
            return jwt.decode(token, options={"verify_signature": False}).get("type") == OAUTH_ACCESS
        except jwt.InvalidTokenError:
            return False

    async def caller(self, token: str) -> Dict[str, Any]:
        claims = _claims(token, self._resource.url)
        if claims is None:
            raise AuthenticationError("The access token is invalid, has expired or is for another server",
                                      code="INVALID_TOKEN")
        if not await connection_is_live(self._auth, claims["sub"], claims["grant_id"]):
            raise AuthenticationError("This connection was ended. Connect the app again.", code="TOKEN_REVOKED")
        try:
            user = await caller_for_user(self._auth, claims["sub"])
        except NotFoundError:
            raise AuthenticationError("The account of this connection no longer exists", code="INVALID_TOKEN") from None
        return {**user, "oauth_client_id": claims["client_id"]}

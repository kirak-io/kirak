# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Core admin router -- cross-cutting administrative endpoints.

Mounted at /admin by mount_routers(). All routes require admin or system role.
"""
import os
import time

from fastapi import APIRouter, Body, Query, Request
from fastapi.responses import JSONResponse

from . import access_levels
from .context import set_request_context
from .error_response import create_success_response
from .exceptions import KirakException, NotFoundError, ValidationError
from .route_operation import route_answer
from .utils.redis_keys import redis_key

LISTING_NOT_SUPPORTED = "LISTING_NOT_SUPPORTED"
_ADMIN_ROLE = "admin"

# What the routes answer with (route_answer): a counter in Redis, or a kirak_rate_limits row without Redis
_COUNTER = {
    "type": "object",
    "required": ["key", "count"],
    "properties": {
        "key": {"type": "string", "examples": ["auth:login:203.0.113.7"]},
        "count": {"type": "integer", "description": "Requests counted in the window.", "examples": [3]},
        "window_seconds": {"type": "integer", "description": "With Redis.", "examples": [60]},
        "reset_at": {"type": "integer", "description": "With Redis: Unix time the oldest request ages out.",
                     "examples": [1788000060]},
        "window_start": {"type": "string", "description": "Without Redis: when the window began.",
                         "examples": ["2026-08-27 10:11:12"]},
    },
}
_ONE_COUNTER = {**_COUNTER, "properties": {
    **_COUNTER["properties"],
    "backend": {"type": "string", "enum": ["redis", "db"], "description": "Where the counter is kept."},
}, "required": ["key", "count", "backend"]}


async def _redis_counter(client, rl_key: str):
    """{count, window_seconds, reset_at} of one Redis rate-limit counter, or None without a
    request in its window. The window is not stored: each allowed request adds its timestamp
    and sets the key to expire one window later (redis_rate_limit.py), so the window is the
    time since the newest request plus the time left to live."""
    newest = await client.zrange(rl_key, -1, -1, withscores=True)
    ttl_ms = await client.pttl(rl_key)
    if not newest or ttl_ms is None or ttl_ms < 0:
        return None
    now = time.time()
    window = round(now - float(newest[0][1]) + ttl_ms / 1000)
    in_window = await client.zrangebyscore(rl_key, now - window, "+inf", withscores=True)
    if not in_window:
        return None
    return {
        "count": len(in_window),
        "window_seconds": window,
        "reset_at": int(float(in_window[0][1]) + window),  # when the oldest request ages out
    }


async def _scan_keys(client, pattern: str, limit: int) -> list:
    """Up to `limit` keys matching `pattern`. A Redis user shared by several apps cannot be
    allowed SCAN (an ACL does not limit it to a key prefix), so a refusal is reported as the
    listing being unavailable; reading or resetting one counter by its key still works."""
    from redis.exceptions import NoPermissionError

    cursor, keys = 0, []
    try:
        while True:
            cursor, batch = await client.scan(cursor, match=pattern, count=200)
            keys.extend(batch)
            if cursor == 0 or len(keys) >= limit:
                return keys[:limit]
    except NoPermissionError as exc:
        raise KirakException(
            "Listing rate-limit counters needs the Redis SCAN command, which this app's Redis user "
            "may not run (as on a Redis shared by several apps). Get or reset one counter by its key: "
            "GET or DELETE /admin/rate-limits/{key}.",
            code=LISTING_NOT_SUPPORTED, status_code=501,
        ) from exc


def _row_counts(result: dict) -> dict:
    """Rows returned per root field of a GraphQL result, for the audit event (never the rows)."""
    data = result.get("data") if isinstance(result, dict) else None
    if not isinstance(data, dict):
        return {}
    return {key: len(value) if isinstance(value, list) else 1 for key, value in data.items()}


def get_router(auth, kirak):
    """
    Build the admin APIRouter.

    auth  -- auth module instance; used for the role check and as the CRUD engine's
             auth backend when dispatch resolves the caller from the JWT.
    kirak -- KirakInstance; DB operations delegate to kirak.fetch / kirak.destroy.
    """
    router = APIRouter()

    async def _redis_client():
        """The Redis client; 503 when KIRAK_REDIS_URL is set but Redis cannot be reached."""
        from .utils.redis_client import get_redis_client
        client = await get_redis_client()
        if client is None:
            raise KirakException("Redis unavailable", code="SERVICE_UNAVAILABLE", status_code=503)
        return client

    async def _require_admin(request: Request) -> None:
        """401 without a credential, 403 unless the caller is an admin (or Kirak's own code)."""
        from kirak.auth.operations.get_current_user import require_access, resolve_caller
        require_access(access_levels.ADMIN, await resolve_caller(auth, request))

    # ------------------------------------------------------------------
    # Admin data routes: read-only GraphQL over internal models
    # ------------------------------------------------------------------

    async def _admin_data_caller(request: Request):
        """The caller and the internal models its key opens. Only an admin API key with
        admin:models scopes gets past; every other caller, signed in or not, gets 404, so the
        routes reveal nothing. An invalid credential is still 401."""
        from kirak.auth.operations.get_current_user import resolve_caller
        from kirak.auth.utils.api_key_scopes import (
            ADMIN_MODELS_STATE_KEY, has_admin_scope, scoped_admin_models,
        )
        # Marked before the caller is resolved: a scoped key is refused on any unmarked request.
        setattr(request.state, ADMIN_MODELS_STATE_KEY, True)
        caller = await resolve_caller(auth, request)
        scopes = caller.get("api_key_scopes") or []
        if caller.get("role") not in access_levels.ADMIN_ROLES or not has_admin_scope(scopes):
            raise NotFoundError("The requested resource does not exist")
        return caller, scoped_admin_models(scopes, _models())

    def _models() -> dict:
        """The CRUD engine's models: the app's plus Kirak's own tables (users, payments, ...),
        which kirak.models (the app's models file) does not hold."""
        return kirak._crud_engine.models

    def _model_listing(name: str) -> dict:
        from .access import AccessPolicyEngine
        from .operations.graphql import _queryable_fields
        from .utils.model_manager import ModelManager

        config = _models()[name]
        schema = config.get("schema", {})
        readable = set(ModelManager.get_allowed_fields_for_role(config, _ADMIN_ROLE, "read"))
        fields = [
            {"name": field, "type": (schema.get(field) or {}).get("type", "string"),
             "readable": field in readable,
             "searchable": bool((schema.get(field) or {}).get("searchable")) and field in readable}
            for field in sorted(_queryable_fields(config), key=lambda f: (f not in schema, f))
        ]
        probe = {"role": _ADMIN_ROLE, "user_id": None}
        operations = [op for op in ("fetch", "search")
                      if AccessPolicyEngine.check_and_get_rls(config, op, probe)[0]]
        return {"name": name, "fields": fields, "operations": operations}

    @router.get("/models", include_in_schema=False)
    async def list_admin_models(request: Request):
        """The internal models this key may read through POST /admin/graphql, with each field
        and whether the admin role may read it (GraphQL introspection is off)."""
        set_request_context(request)
        _, models = await _admin_data_caller(request)
        return create_success_response([_model_listing(m) for m in models], message="Admin models")

    @router.post("/graphql", include_in_schema=False)
    async def admin_graphql(request: Request, payload: dict = Body(...)):
        """Read-only GraphQL over the internal models this key's admin:models scopes open:
        queries only, those models only as root fields, at most 200 rows per root field, the
        models' own access rules and rate limits. Every call is an audit event."""
        from kirak.monitoring.audit import emit_audit_event
        from .operations.graphql import rate_limit_targets
        from .utils.crud_rate_limit import check_rate_limit

        set_request_context(request)
        caller, models = await _admin_data_caller(request)
        query = payload.get("query")
        variables = payload.get("variables") or {}
        if not isinstance(query, str) or not isinstance(variables, dict):
            raise ValidationError("query (a string) is required; variables is an object")
        tightest: dict = {}
        targets = rate_limit_targets(_models(), query, variables)
        for target_model, operation in targets:
            rl_resp, rl_hdrs = await check_rate_limit(kirak, target_model, operation, request)
            if rl_resp is not None:
                return rl_resp
            if rl_hdrs and (not tightest or int(rl_hdrs["X-RateLimit-Remaining"]) < int(tightest["X-RateLimit-Remaining"])):
                tightest = rl_hdrs
        result = await kirak.graphql({"query": query, "variables": variables, "admin_models": models})
        emit_audit_event(
            "admin.models.read",
            actor_id=caller.get("user_id"),
            metadata={"models": sorted({m for m, _ in targets}), "rows": _row_counts(result)},
        )
        response = JSONResponse(content=result)
        for key, value in tightest.items():
            response.headers[key] = value
        return response

    # ------------------------------------------------------------------
    # Rate limit counters
    # ------------------------------------------------------------------

    @router.get("/rate-limits", openapi_extra=route_answer({"type": "array", "items": _COUNTER}))
    async def list_rate_limits(
        request: Request,
        prefix: str = Query(default="", description="Filter keys by prefix"),
        limit: int = Query(default=100, ge=1, le=1000),
    ):
        """List current rate limit counters (admin only)."""
        set_request_context(request)
        await _require_admin(request)
        redis_url = os.getenv("KIRAK_REDIS_URL", "").strip()
        if redis_url:
            client = await _redis_client()
            rl_root = redis_key("rl", "")
            pattern = f"{rl_root}{prefix}*"
            keys = await _scan_keys(client, pattern, limit)
            keys = keys[:limit]
            items = []
            for raw_key in keys:
                k = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
                counter = await _redis_counter(client, k)
                if counter:
                    items.append({"key": k[len(rl_root):], **counter})
        else:
            where = {"key__like": f"{prefix}%"} if prefix else None
            result = await kirak.fetch("kirak_rate_limits", where, limit=limit)
            items = [
                {"key": r["key"], "count": r["count"], "window_start": str(r["window_start"])}
                for r in (result.get("data") or [])
            ]
        return create_success_response(items, message="Rate limit counters")

    @router.get("/rate-limits/{key:path}", openapi_extra=route_answer(_ONE_COUNTER))
    async def get_rate_limit(key: str, request: Request):
        """Get the current counter for a specific rate limit key (admin only)."""
        set_request_context(request)
        await _require_admin(request)
        redis_url = os.getenv("KIRAK_REDIS_URL", "").strip()
        if redis_url:
            client = await _redis_client()
            counter = await _redis_counter(client, redis_key("rl", key))
            if not counter:
                raise NotFoundError(f"No rate limit counter for '{key}'", resource_type="rate_limit")
            data = {"key": key, **counter, "backend": "redis"}
        else:
            result = await kirak.fetch("kirak_rate_limits", {"key": key})
            rows = result.get("data") or []
            if not rows:
                raise NotFoundError(f"No rate limit counter for '{key}'", resource_type="rate_limit")
            r = rows[0]
            data = {"key": r["key"], "count": r["count"], "window_start": str(r["window_start"]), "backend": "db"}
        return create_success_response(data, message="Rate limit counter")

    @router.delete("/rate-limits/{key:path}", openapi_extra=route_answer({
        "type": "object", "required": ["key", "reset"],
        "properties": {"key": {"type": "string", "examples": ["auth:login:203.0.113.7"]},
                       "reset": {"type": "boolean", "enum": [True]}},
    }))
    async def reset_rate_limit(key: str, request: Request):
        """Reset (delete) the rate limit counter for a specific key (admin only)."""
        set_request_context(request)
        await _require_admin(request)
        redis_url = os.getenv("KIRAK_REDIS_URL", "").strip()
        if redis_url:
            client = await _redis_client()
            await client.delete(redis_key("rl", key))
        else:
            await kirak.destroy("kirak_rate_limits", {"key": key})
        return create_success_response({"key": key, "reset": True}, message="Rate limit counter reset")

    return router

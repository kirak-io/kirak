# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Per-model, per-operation rate limiting for CRUD routes.

models.json schema (added to any model):

    Flat format (applies to all operations):
        "rate_limit": {
            "max_requests": 100,
            "window_seconds": 60,
            "per": "ip"           // "ip" | "user" | "model"
        }

    Per-operation format:
        "rate_limit": {
            "default": {"max_requests": 100, "window_seconds": 60, "per": "ip"},
            "create":  {"max_requests": 10,  "window_seconds": 60, "per": "user"},
            "delete":  {"max_requests": 5,   "window_seconds": 3600, "per": "user"}
        }

Key semantics:
    "ip"    -- one window per remote IP address (default)
    "user"  -- one window per signed-in user (Bearer JWT, API key or auth cookie); guests per IP
    "model" -- one shared global window for the entire model + operation

An unreachable Redis is counted in the database instead. When neither can count, the
request is allowed (fail-open) except on auth routes, which answer 503 AUTH_UNAVAILABLE.
"""
from __future__ import annotations

import ipaddress
import os
from functools import lru_cache
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi import Request
from fastapi.responses import JSONResponse


# ---------------------------------------------------------------------------
# IP extraction
# ---------------------------------------------------------------------------

@lru_cache(maxsize=32)
def _networks(trusted: Tuple[str, ...]) -> Tuple[Any, ...]:
    """trusted_proxy_ips entries as networks: an exact IP is a /32 (or /128). Raises ValueError for
    an entry that is neither; kirak.json validation reports it at startup."""
    return tuple(ipaddress.ip_network(entry.strip(), strict=False) for entry in trusted)


def _is_trusted(ip: str, networks: Tuple[Any, ...]) -> bool:
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(address in network for network in networks)


def _header_ip(request: Request, header: str) -> Optional[str]:
    value = request.headers.get(header, "").strip()
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


def extract_client_ip(request: Request, trusted_proxy_ips: Optional[List[str]] = None,
                      client_ip_header: str = "") -> str:
    """
    Return the real client IP.

    When the connecting IP is in trusted_proxy_ips (exact IPs or CIDR ranges), reads
    client_ip_header first when one is set (a CDN's own header, such as CF-Connecting-IP), then
    X-Forwarded-For, returning the rightmost entry that is not itself a trusted proxy, then
    X-Real-IP.  Proxies like nginx ($proxy_add_x_forwarded_for) and AWS ALB append the real
    client IP, so the rightmost non-trusted entry is the one the proxy observed -- the leftmost
    is client-controlled and can be spoofed. client_ip_header is only as safe as the guarantee
    that every request comes through the proxy that sets it.
    Without trusted_proxy_ips, always returns request.client.host.
    """
    direct_ip = request.client.host if request.client else "unknown"
    if not trusted_proxy_ips:
        return direct_ip
    networks = _networks(tuple(trusted_proxy_ips))
    if not _is_trusted(direct_ip, networks):
        return direct_ip
    header_ip = _header_ip(request, client_ip_header) if client_ip_header else None
    if header_ip:
        return header_ip
    forwarded_for = request.headers.get("x-forwarded-for", "").strip()
    if forwarded_for:
        for ip in reversed([e.strip() for e in forwarded_for.split(",")]):
            if not _is_trusted(ip, networks):
                return ip
    real_ip = request.headers.get("x-real-ip", "").strip()
    return real_ip if real_ip else direct_ip


def request_client_ip(request: Request) -> str:
    """The client IP of a request to a module route, honoring the app's rate_limit settings: the
    module routes reach the manifest through the app, not through their module."""
    state = getattr(request.scope.get("app"), "state", None)
    return app_client_ip(request, getattr(state, "kirak", None))


def app_client_ip(request: Request, kirak: Any) -> str:
    """The client IP of a request, by the app's rate_limit.trusted_proxy_ips and client_ip_header."""
    rate_limit = getattr(getattr(kirak, "manifest", None), "rate_limit", None)
    return extract_client_ip(request, list(getattr(rate_limit, "trusted_proxy_ips", None) or []),
                             getattr(rate_limit, "client_ip_header", None) or "")


def app_trusts_proxy(request: Request, kirak: Any) -> bool:
    """Whether the connection comes from one of the app's rate_limit.trusted_proxy_ips."""
    rate_limit = getattr(getattr(kirak, "manifest", None), "rate_limit", None)
    trusted = tuple(getattr(rate_limit, "trusted_proxy_ips", None) or ())
    if not trusted or request.client is None:
        return False
    return _is_trusted(request.client.host, _networks(trusted))


# ---------------------------------------------------------------------------
# Per-operation config resolution
# ---------------------------------------------------------------------------

def _resolve_rl_config(
    rl_config: Dict[str, Any],
    operation: str,
) -> Dict[str, Any]:
    """
    Resolve the effective rate limit config for a specific operation.

    Flat format:          {"max_requests": N, "window_seconds": N, "per": "ip"}
    Per-operation format: {"default": {...}, "create": {...}, ...}
    """
    if "max_requests" in rl_config:
        return rl_config
    return rl_config.get(operation) or rl_config.get("default") or {}


def effective_rate_limit(
    manifest_rl: Any, model_rl: Optional[Dict[str, Any]], operation: str
) -> Optional[Dict[str, Any]]:
    """The limit a CRUD operation runs under -- {"max_requests", "window_seconds", "per",
    "from_model"} -- or None when it is not limited. Shared by enforcement and by the API
    description (/docs, openapi.json), so they cannot disagree.

    None when rate limiting is off in kirak.json or the model sets {"enabled": false}. A
    model's rate_limit only overrides the global default: absent, empty, only
    {"enabled": true}, or a per-operation block with no entry (and no "default") for this
    operation all inherit the default, per IP.
    """
    if manifest_rl is not None and not getattr(manifest_rl, "enabled", True):
        return None
    if model_rl and model_rl.get("enabled") is False:
        return None
    config = _resolve_rl_config(model_rl, operation) if model_rl else {}
    if config:
        return {
            "max_requests": int(config.get("max_requests", 100)),
            "window_seconds": int(config.get("window_seconds", 60)),
            "per": str(config.get("per", "ip")).lower(),
            "from_model": True,
        }
    if manifest_rl is None:
        return None
    return {
        "max_requests": manifest_rl.default_max_requests,
        "window_seconds": manifest_rl.default_window_seconds,
        "per": "ip",
        "from_model": False,
    }


# ---------------------------------------------------------------------------
# Core enforcement helpers
# ---------------------------------------------------------------------------

async def _count_request(key: str, max_requests: int, window_seconds: int, db: Any, logger: Any,
                         record: bool) -> Tuple[int, int]:
    """Count the request in Redis when KIRAK_REDIS_URL is set, else in the database. Redis that
    cannot be reached falls back to the database, so a Redis outage does not lift the limit."""
    from .rate_limit import RateLimiter, RateLimitExceeded

    if os.getenv("KIRAK_REDIS_URL", "").strip():
        from .redis_rate_limit import RedisRateLimiter
        try:
            return await RedisRateLimiter(max_requests, window_seconds).check(key, record)
        except RateLimitExceeded:
            raise
        except Exception as exc:
            logger.warning("[RATE_LIMIT] Redis unreachable, counting in the database: %s", exc)
    if db is None:
        raise RuntimeError("no database to count the request in")
    return await RateLimiter(db, max_requests, window_seconds).check(key, record)


def _rate_limit_unavailable() -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={
            "statusCode": 503,
            "status": "error",
            "error": "AUTH_UNAVAILABLE",
            "message": "Could not check the rate limit. Please try again later.",
            "data": None,
        },
    )


async def enforce_rate_limit(
    key: str,
    max_requests: int,
    window_seconds: int,
    db: Any = None,
    logger: Any = None,
    fail_closed: bool = False,
    record: bool = True,
) -> Tuple[Optional[JSONResponse], Dict[str, str]]:
    """
    Check a pre-built rate-limit key against Redis (preferred), else the DB. When Redis is
    unreachable the DB is used. With record=False the request is checked but not counted.

    Returns:
        (None, quota_headers)         -- request is allowed
        (JSONResponse(429), {})       -- limit exceeded
        (JSONResponse(503), {})       -- no backend could count, fail_closed (auth routes)
        (None, {})                    -- no backend could count, fail-open

    quota_headers (when allowed): X-RateLimit-Limit, X-RateLimit-Remaining,
    X-RateLimit-Reset.
    """
    import logging as _logging
    from .rate_limit import RateLimitExceeded

    _logger = logger or _logging.getLogger("kirak.rate_limit")
    try:
        remaining, reset_ts = await _count_request(key, max_requests, window_seconds, db, _logger, record)
    except RateLimitExceeded as exc:
        return JSONResponse(
            status_code=429,
            content={
                "statusCode": 429,
                "status": "error",
                "error": "RATE_LIMIT_EXCEEDED",
                "message": "Too many requests. Please try again later.",
                "data": None,
            },
            headers={"Retry-After": str(exc.retry_after)},
        ), {}
    except Exception as exc:
        if fail_closed:
            _logger.error("[RATE_LIMIT] No backend could count %s; refusing (fail-closed): %s", key, exc)
            return _rate_limit_unavailable(), {}
        _logger.warning("[RATE_LIMIT] Backend error (fail-open): %s", exc)
        return None, {}

    headers: Dict[str, str] = {
        "X-RateLimit-Limit": str(max_requests),
        "X-RateLimit-Remaining": str(max(0, remaining)),
        "X-RateLimit-Reset": str(reset_ts),
    }
    return None, headers


async def check_rate_limit(
    kirak: Any,
    model_name: str,
    operation: str,
    request: Request,
) -> Tuple[Optional[JSONResponse], Dict[str, str]]:
    """
    Check the per-model rate limit for operation against request.

    Returns (JSONResponse(429), {}) if exceeded, (None, quota_headers) otherwise.
    Never raises -- all errors are swallowed and the request is allowed through.
    """
    try:
        manifest_rl = getattr(getattr(kirak, "manifest", None), "rate_limit", None)
        model_rl = kirak.models.get(model_name, {}).get("rate_limit")
        limit = effective_rate_limit(manifest_rl, model_rl, operation)
        if limit is None:
            return None, {}
        max_requests, window_seconds, per = limit["max_requests"], limit["window_seconds"], limit["per"]

        if per == "user":
            key = await _key_by_user(kirak, model_name, operation, request)
        elif per == "model":
            key = f"crud:{model_name}:{operation}"
        else:  # "ip" (default)
            ip = app_client_ip(request, kirak)
            key = f"crud:{model_name}:{operation}:ip:{ip}"

        return await enforce_rate_limit(key, max_requests, window_seconds, db=kirak.db)

    except Exception as _rl_err:
        import logging as _logging
        _logging.getLogger("kirak.crud_rate_limit").warning(
            "[RATE_LIMIT] Backend error (fail-open): %s", _rl_err
        )
        return None, {}


async def check_tool_rate_limit(
    kirak: Any,
    model_name: str,
    operation: str,
    caller: Any,
    client_ip: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    The model's rate limit for a CRUD operation called as a tool (MCP servers, AI agents),
    which never pass through the REST routes. Returns the 429 error envelope when exceeded,
    None otherwise; fails open like check_rate_limit.

    The keys are REST's, so REST and tool calls of one caller share one window. Without a
    request there is no IP to key on: "ip" falls back to the caller's user id, and a guest
    without a client_ip counts in one shared "anon" window.
    """
    try:
        manifest_rl = getattr(getattr(kirak, "manifest", None), "rate_limit", None)
        model_rl = (getattr(kirak, "models", None) or {}).get(model_name, {}).get("rate_limit")
        limit = effective_rate_limit(manifest_rl, model_rl, operation)
        if limit is None:
            return None
        user_id = (caller or {}).get("user_id") or (caller or {}).get("id")
        if limit["per"] == "model":
            key = f"crud:{model_name}:{operation}"
        elif limit["per"] == "ip" and client_ip:
            key = f"crud:{model_name}:{operation}:ip:{client_ip}"
        elif user_id is not None:
            key = f"crud:{model_name}:{operation}:user:{user_id}"
        else:
            key = f"crud:{model_name}:{operation}:user:anon:{client_ip or 'anon'}"

        refused, _ = await enforce_rate_limit(key, limit["max_requests"], limit["window_seconds"],
                                              db=getattr(kirak, "db", None))
        if refused is None:
            return None
        import json as _json
        return _json.loads(refused.body)
    except Exception as _rl_err:
        import logging as _logging
        _logging.getLogger("kirak.crud_rate_limit").warning(
            "[RATE_LIMIT] Backend error (fail-open): %s", _rl_err
        )
        return None


async def _key_by_user(kirak: Any, model_name: str, operation: str, request: Request) -> str:
    """The per-user key: the caller as the operation resolves it (Bearer JWT, API key or auth
    cookie). Authentication is cached on the request, so the operation reuses this result and
    an API key is looked up once. A guest, or a credential that does not authenticate (the
    operation then answers its 401), counts per IP."""
    user_id = None
    auth = getattr(kirak, "auth", None)
    if auth is not None:
        from ...auth.operations.get_current_user import resolve_caller
        from ..exceptions import KirakException
        try:
            caller = await resolve_caller(auth, request)
            user_id = caller.get("user_id") or caller.get("id")
        except KirakException:
            user_id = None  # refused credential: counted per IP, the operation answers 401
    if user_id is None:
        user_id = f"anon:{app_client_ip(request, kirak)}"
    return f"crud:{model_name}:{operation}:user:{user_id}"


# ---------------------------------------------------------------------------
# Public dependency factory for custom application routes
# ---------------------------------------------------------------------------

def rate_limit_dep(key: str, max_requests: int, window_seconds: int) -> Callable:
    """
    FastAPI dependency factory for rate limiting custom routes.

    Returns a callable for use with FastAPI's Depends(). Raises HTTP 429
    when the limit is exceeded. Reads the database pool from request.app.state.db.

    Usage::

        from fastapi import Depends, Request
        from kirak.core.utils.crud_rate_limit import rate_limit_dep

        @app.post("/search")
        async def search(
            request: Request,
            _: None = Depends(rate_limit_dep("search:global", 10, 60))
        ):
            ...
    """
    async def _dep(request: Request) -> None:
        db = None
        try:
            db = request.app.state.db
        except Exception:
            pass
        response, _ = await enforce_rate_limit(key, max_requests, window_seconds, db=db)
        if response is not None:
            from fastapi import HTTPException
            raise HTTPException(
                status_code=429,
                detail={"message": "Too many requests. Please try again later."},
                headers={"Retry-After": response.headers["Retry-After"]},
            )

    return _dep

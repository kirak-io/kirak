# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The five method operations (get, post, put, patch, delete): one call to the provider's API as the signed-in
user, for the app's UI through the proxy routes and for agents and MCP tools. Also check_connection, which runs
the profile's verify request and reports the scopes the provider did not grant."""
import time
from typing import Any, Dict, List, Set, Tuple
from urllib.parse import parse_qsl

from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException
from .. import store
from ..instances import instance
from ..limits import CHECK_PER_USER, enforce
from ..provider_errors import OK, SCOPE_MISSING, classify
from ..tokens import split_scopes
from .connect import caller_id

MAX_RESPONSE_BYTES = 64 * 1024
MISSING_SCOPE_CODE = "INTEGRATION_SCOPE_MISSING"
WITH_BODY = frozenset({"POST", "PUT", "PATCH"})


def check_path(path: Any) -> str:
    """A path on the instance's API: relative, rooted, no scheme or host, and no parent segments. A token must not
    be sent to an address that the app or a model wrote in full."""
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//") or "\\" in path:
        raise KirakException("path must start with / and name a path on the integration's API",
                             code="INTEGRATION_PATH_INVALID", status_code=400)
    if "://" in path or ".." in path.split("?", 1)[0].split("/"):
        raise KirakException("path must not contain a scheme, a host or '..'", code="INTEGRATION_PATH_INVALID",
                             status_code=400)
    return path


def _body_of(response: Any) -> Any:
    if not response.content:
        return None
    try:
        return response.json()
    except ValueError:
        return response.text


async def call(module: Any, method: str, payload: Dict[str, Any], user_id: Any) -> Dict[str, Any]:
    path = check_path(payload["path"])
    query = payload.get("query") or {}
    body = payload.get("body") if method in WITH_BODY else None
    started = time.monotonic()
    async with module.client(payload["integration"], user_id=user_id) as api:
        response = await api.request(method, path, params=query or None, json=body)
    if len(response.content) > MAX_RESPONSE_BYTES:
        raise KirakException(f"The response is larger than {MAX_RESPONSE_BYTES} bytes",
                             code="INTEGRATION_RESPONSE_TOO_LARGE", status_code=413)
    answer = classify(response, instance(module, payload["integration"]).effective["errors"])
    return create_success_response(data={"status": response.status_code, "body": _body_of(response),
                                         "provider_error": answer.code if answer.kind != OK else None,
                                         "elapsed_ms": int((time.monotonic() - started) * 1000)})


def _method_op(method: str):
    async def operation(module: Any, model_name: Any, payload: Dict[str, Any], current_user: Any) -> Dict[str, Any]:
        return await call(module, method, payload, caller_id(current_user))
    return operation


_get = _method_op("GET")
_post = _method_op("POST")
_put = _method_op("PUT")
_patch = _method_op("PATCH")
_delete = _method_op("DELETE")


def missing_scopes(provider: Any, granted: Set[str]) -> List[str]:
    """The scopes the instance asks for that the provider did not grant. Not missing: the profile's offline scope
    (services do not echo it; the refresh token proves it), and a scope granted under another name or implied by
    a wider one (the profile's scopes.satisfied_by)."""
    effective = getattr(provider, "effective", {})
    offline = effective.get("offline_scope")
    satisfied_by = effective.get("scope_satisfied_by") or {}
    missing = []
    for scope in getattr(provider, "scopes", []) or []:
        if scope == offline or scope in granted or granted & set(satisfied_by.get(scope, ())):
            continue
        missing.append(scope)
    return sorted(missing)


def target_of(raw: str) -> Tuple[str, Dict[str, Any]]:
    """The provider path and query from a proxy route's `path` parameter, which carries its own query string."""
    path, _, query = raw.partition("?")
    return path, dict(parse_qsl(query))


async def _check_connection(module: Any, model_name: Any, payload: Dict[str, Any], current_user: Any) -> Dict[str, Any]:
    user_id = caller_id(current_user)
    await enforce(module, f"check:user:{user_id}", CHECK_PER_USER)
    name = payload["integration"]
    provider = instance(module, name)
    rows = await store.find(module._kirak, {"id": payload["connection_id"], "user_id": user_id, "integration": name})
    if not rows:
        raise KirakException("No such connection for this user", code="INTEGRATION_CONNECTION_NOT_FOUND",
                             status_code=404)
    row = rows[0]
    missing = missing_scopes(provider, set(split_scopes(row.get("scopes") or "")))
    result: Dict[str, Any] = {
        "integration": name,
        "connection_id": row["id"],
        "status": row.get("status"),
        "missing_scopes": missing,
        "code": MISSING_SCOPE_CODE if missing else None,
        "verified": None,
        "provider_error": None,
    }
    verify = getattr(provider, "verify", None) or provider.effective.get("verify") or {}
    if verify.get("path"):
        started = time.monotonic()
        async with module.client(name, user_id=user_id, connection_id=row["id"]) as api:
            response = await api.request(verify.get("method") or "GET", verify["path"], json=verify.get("body"))
        answer = classify(response, provider.effective["errors"])
        result.update(verified=answer.kind == OK, provider_error=answer.code if answer.kind != OK else None,
                      http_status=response.status_code, elapsed_ms=int((time.monotonic() - started) * 1000))
        if answer.kind == SCOPE_MISSING:
            result["code"] = MISSING_SCOPE_CODE
    return create_success_response(data=result)


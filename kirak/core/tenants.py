# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
The caller's tenant memberships, looked up once per dispatch (tenant scoping).

    dispatch (a caller with a user_id, not system)
      -> request cache (outside a transaction), keyed by user_id
      -> else: auth_tenant_members rows of the user, as system
               the tenant table's live ids, in chunks of its max_limit
      -> caller["tenant_memberships"] = [{tenant_id, role, is_default}]

Both reads go through the CRUD engine's fetch, as system: no SQL of its own, the transaction's
connection inside kirak.transaction(), and the soft-delete filter on the tenant table. A write
to either table clears the request's cached lists.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any, Dict, List, Optional

from .builtin_models import TENANT_MEMBERS_MODEL, find_tenant_table
from .context import as_system, get_request_context
from .exceptions import ConfigurationError, KirakException
from .utils.db_conn import active_transaction, on_commit
from .utils.route_parameters import build_params

TOO_MANY_MEMBERSHIPS = "TENANT_MEMBERSHIPS_LIMIT"
# fetch.py's max_limit when a model sets none.
_DEFAULT_MAX_LIMIT = 1000
# The request.state attribute holding user_id -> memberships for the current request.
_CACHE_ATTR = "kirak_tenant_memberships"
# Operations after which a cached membership list may be stale.
_WRITES = frozenset({"create", "update", "upsert", "delete", "destroy", "restore"})

# The user whose lookup is running in this task, to catch a hook that starts it again.
_looking_up: ContextVar[Optional[Any]] = ContextVar("kirak_tenant_lookup", default=None)


class TenantLookup:
    """Membership lookups for one Kirak instance, reading through its CRUD engine."""

    def __init__(self, crud_engine: Any) -> None:
        self._crud = crud_engine
        models = crud_engine.models or {}
        self.enabled = TENANT_MEMBERS_MODEL in models
        self.tenant_table = find_tenant_table(models)
        self._members_limit = _max_limit(models.get(TENANT_MEMBERS_MODEL))
        self._tenant_limit = _max_limit(models.get(self.tenant_table))

    def applies_to(self, caller: Dict[str, Any]) -> bool:
        """Whether this caller gets memberships: a user, in an app with tenant models."""
        return self.enabled and caller.get("role") != "system" and caller.get("user_id") is not None

    async def memberships(self, caller: Dict[str, Any], model_name: Any) -> List[Dict[str, Any]]:
        """The caller's memberships: from the request cache when one applies, else looked up."""
        user_id = caller["user_id"]
        cache = _request_cache()
        if cache is not None and user_id in cache:
            return cache[user_id]
        found = await self.load(user_id, model_name)
        if cache is not None:
            cache[user_id] = found
        return found

    async def load(self, user_id: Any, model_name: Any = None) -> List[Dict[str, Any]]:
        """Look the user's memberships up now, with no cache. A failure raises: a caller is never
        given a guessed or partial list."""
        if _looking_up.get() == user_id:
            raise ConfigurationError(
                f"A hook calls Kirak on '{model_name}' without as_system() while the tenant memberships "
                f"of user {user_id} are being looked up. Hooks on {TENANT_MEMBERS_MODEL} and the tenant "
                f"table run inside that lookup; wrap their Kirak calls in as_system()."
            )
        token = _looking_up.set(user_id)
        try:
            with as_system():
                rows = await self._member_rows(user_id)
                live = await self._live_tenants([row["tenant_id"] for row in rows])
        finally:
            _looking_up.reset(token)
        return [
            {"tenant_id": row["tenant_id"], "role": row["role"], "is_default": bool(row.get("is_default"))}
            for row in rows
            if live is None or str(row["tenant_id"]) in live
        ]

    def watches(self, model_name: Any, operation: str) -> bool:
        """Whether this write can change someone's memberships."""
        return self.enabled and operation in _WRITES and model_name in (TENANT_MEMBERS_MODEL, self.tenant_table)

    async def _member_rows(self, user_id: Any) -> List[Dict[str, Any]]:
        result = await self._crud.dispatch(TENANT_MEMBERS_MODEL, "fetch", build_params(
            where={"user_id": user_id}, limit=self._members_limit))
        rows = result.get("data") or []
        if len(rows) >= self._members_limit:
            # A full page may have cut the list; Core sets this limit, so no app setting reaches it.
            raise KirakException(
                f"User {user_id} has {self._members_limit} or more tenant memberships, the most one "
                f"read returns; their list would be incomplete.",
                code=TOO_MANY_MEMBERSHIPS,
            )
        return rows

    async def _live_tenants(self, tenant_ids: List[Any]) -> Optional[set]:
        """The ids, as strings, of these tenants that exist and are not soft-deleted; None without
        a tenant table. Read in chunks of the tenant table's max_limit, which caps every fetch."""
        if self.tenant_table is None:
            return None
        live: set = set()
        for start in range(0, len(tenant_ids), self._tenant_limit):
            chunk = tenant_ids[start:start + self._tenant_limit]
            result = await self._crud.dispatch(self.tenant_table, "fetch", build_params(
                where={"id__in": chunk}, limit=len(chunk)))
            live.update(str(row["id"]) for row in result.get("data") or [])
        return live


async def forget_memberships() -> None:
    """Clear every cached membership list of the current request, and again after the enclosing
    transaction commits: a hook runs outside the transaction and may cache the list before the
    commit."""
    _clear_request_cache()
    if active_transaction() is not None:
        await on_commit(_clear_request_cache)


def _request_cache() -> Optional[Dict[Any, List[Dict[str, Any]]]]:
    """The current request's user_id -> memberships, or None when nothing may be cached: no
    request, or inside a transaction, whose writes could still roll back."""
    request = get_request_context()
    if request is None or active_transaction() is not None:
        return None
    cache = getattr(request.state, _CACHE_ATTR, None)
    if cache is None:
        cache = {}
        setattr(request.state, _CACHE_ATTR, cache)
    return cache


def _clear_request_cache() -> None:
    request = get_request_context()
    if request is not None and getattr(request.state, _CACHE_ATTR, None):
        setattr(request.state, _CACHE_ATTR, {})


def _max_limit(model_config: Optional[Dict[str, Any]]) -> int:
    return (model_config or {}).get("max_limit", _DEFAULT_MAX_LIMIT)

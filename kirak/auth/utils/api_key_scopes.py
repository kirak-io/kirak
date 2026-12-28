# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
API key scopes: a key created with scopes works only where they name, so a leaked key opens
that and nothing else -- not the REST API, not another MCP server. A key without scopes works
everywhere, as before.

    "scopes": ["mcp:support", "mcp:orders"]          the MCP servers named
    "scopes": ["admin:models"]                       the admin data routes, every internal model
                                                     whose fetch rule admits the admin role
    "scopes": ["admin:models:users"]                 the admin data routes, those models only

A key passes where any one of its scopes matches. The MCP server and the admin data routes
mark their request (MCP_SERVER_STATE_KEY, ADMIN_MODELS_STATE_KEY) before the caller is
resolved; get_auth_dependency refuses a scoped key on any request without a matching mark, so
Kirak calls made while serving that request (hooks, tools) see the same rule.

admin:* scopes only narrow what an admin key may do, and only a system caller mints them.
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

from kirak.core.exceptions import ValidationError

MCP_SCOPE_PREFIX = "mcp:"
ADMIN_SCOPE_PREFIX = "admin:"
ADMIN_MODELS_SCOPE = "admin:models"
# The server part follows mcp.schema.json "name"; a model part, a model key.
SCOPE_PATTERN = re.compile(r"^(mcp:[a-z][a-z0-9_]*|admin:models(:[a-z][a-z0-9_]*)?)$")
MCP_SERVER_STATE_KEY = "kirak_mcp_server"
ADMIN_MODELS_STATE_KEY = "kirak_admin_models"
_ADMIN_PROBE = {"role": "admin", "user_id": None}


def stored_scopes(value: Any) -> List[str]:
    """The scopes of a stored key (a JSON column: a list, or its text on some drivers)."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return [str(s) for s in value] if isinstance(value, list) else []


def requested_scopes(value: Any) -> Optional[List[str]]:
    """create_api_key's scopes, checked for form: None for a key without scopes."""
    if value is None or value == []:
        return None
    if not isinstance(value, list) or not all(isinstance(s, str) and SCOPE_PATTERN.match(s) for s in value):
        raise ValidationError(
            "scopes must be a list of 'mcp:<server name>', 'admin:models' or 'admin:models:<model>' "
            "values, e.g. [\"mcp:support\"]",
            field="scopes",
        )
    return list(dict.fromkeys(value))


def has_admin_scope(scopes: Any) -> bool:
    return any(str(s).startswith(ADMIN_SCOPE_PREFIX) for s in scopes or [])


def admin_model_scope(scopes: Any) -> Tuple[bool, FrozenSet[str]]:
    """What a key's admin:models scopes open: (every eligible model, named models)."""
    every, names = False, set()
    for scope in scopes or []:
        if scope == ADMIN_MODELS_SCOPE:
            every = True
        elif str(scope).startswith(ADMIN_MODELS_SCOPE + ":"):
            names.add(scope[len(ADMIN_MODELS_SCOPE) + 1:])
    return every, frozenset(names)


def admin_readable_internal_models(models: Dict[str, Any]) -> List[str]:
    """The internal models an admin:models scope can open: those whose fetch rule admits the
    admin role. System-only models (auth_tokens, ...) are never among them."""
    from kirak.core.access import AccessPolicyEngine

    eligible = []
    for name, config in models.items():
        if not isinstance(config, dict) or not config.get("internal"):
            continue
        allowed, _, _, _ = AccessPolicyEngine.check_and_get_rls(config, "fetch", _ADMIN_PROBE)
        if allowed:
            eligible.append(name)
    return eligible


def scoped_admin_models(scopes: Any, models: Dict[str, Any]) -> List[str]:
    """The internal models a key's scopes open on the admin data routes, in model order."""
    every, names = admin_model_scope(scopes)
    return [m for m in admin_readable_internal_models(models) if every or m in names]


def refuse_unknown_admin_models(scopes: Any, models: Dict[str, Any]) -> None:
    """A named model must be one an admin:models scope can open."""
    _, names = admin_model_scope(scopes)
    unknown = sorted(names - set(admin_readable_internal_models(models)))
    if unknown:
        raise ValidationError(
            f"admin:models scopes must name internal models the admin role may fetch: {', '.join(unknown)}",
            field="scopes",
        )


def scope_denial(scopes: Any, request: Any) -> Optional[str]:
    """Why a key with these scopes may not be used for this request, or None."""
    if not scopes:
        return None
    state = getattr(request, "state", None)
    server = getattr(state, MCP_SERVER_STATE_KEY, None)
    if isinstance(server, str) and f"{MCP_SCOPE_PREFIX}{server}" in scopes:
        return None
    if getattr(state, ADMIN_MODELS_STATE_KEY, False) and has_admin_scope(scopes):
        return None
    limits = []
    servers = [s[len(MCP_SCOPE_PREFIX):] for s in scopes if s.startswith(MCP_SCOPE_PREFIX)]
    if servers:
        limits.append(f"MCP servers: {', '.join(servers)}")
    if has_admin_scope(scopes):
        limits.append("the admin data routes")
    return f"This API key is limited to {'; '.join(limits)}"

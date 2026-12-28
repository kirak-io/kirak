# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
The caller of a developer's own FastAPI route, as a dependency.

    from kirak import Caller

    @app.get("/my-orders")
    async def my_orders(caller: Caller):                      # any caller, guest included
        return await kirak.fetch("orders", {"status": "pending"})

    @app.post("/reports")
    async def report(caller: dict = Depends(kirak.auth.requires("User"))):   # 401 / 403 first
        ...

Kirak's middleware already makes every request the current one, so a facade call in any route
runs as its caller without either of these. Use them to get the caller dict, to refuse a bad
credential before the route does any work (401), or to require an access level (Guest, User,
Admin, System), with the same answers as Kirak's own routes.
"""
from __future__ import annotations

from typing import Any, Callable, Dict

from fastapi import Depends, Request
from typing_extensions import Annotated

from kirak.core.access_levels import ACCESS_LEVELS
from kirak.core.exceptions import ConfigurationError


async def route_caller(request: Request) -> Dict[str, Any]:
    """The request's caller (Bearer JWT, API key or auth cookie; guest without one). A
    credential that is present but invalid answers 401. The request becomes the current one, so
    the route's Kirak calls run as this caller."""
    from kirak.auth.operations.get_current_user import resolve_caller

    kirak = getattr(request.app.state, "kirak", None)
    if kirak is None:
        raise ConfigurationError("No Kirak app on this FastAPI app: create it with create_kirak_app()")
    return await resolve_caller(kirak.auth, request)


Caller = Annotated[Dict[str, Any], Depends(route_caller)]


def requires(level: str) -> Callable[..., Any]:
    """A dependency that answers 401 MISSING_TOKEN or 403 PERMISSION_DENIED unless the caller
    has `level` (Guest, User, Admin or System), and gives the route the caller."""
    from kirak.auth.operations.get_current_user import require_access

    if level not in ACCESS_LEVELS:
        raise ValueError(f"Unknown access level '{level}'. Use one of: {', '.join(ACCESS_LEVELS)}")

    async def dependency(caller: Caller) -> Dict[str, Any]:
        require_access(level, caller)
        return caller

    return dependency

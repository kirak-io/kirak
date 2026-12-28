# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Work a request starts but does not wait for (updating a key's last use, webhook handlers).

A server process keeps running such a task after the response. A host that may stop the
process once the response is sent installs a keep-alive hook that each task is handed to.
"""

import asyncio
from typing import Any, Awaitable, Callable, Optional

_keep_alive: Optional[Callable[["asyncio.Future[Any]"], None]] = None


def set_keep_alive(hook: Optional[Callable[["asyncio.Future[Any]"], None]]) -> None:
    """Install (or with None remove) the hook each background task is handed to."""
    global _keep_alive
    _keep_alive = hook


def run_in_background(coro: Awaitable[Any]) -> "asyncio.Future[Any]":
    """Start coro without waiting for it; returns its task."""
    task = asyncio.ensure_future(coro)
    if _keep_alive is not None:
        _keep_alive(task)
    return task

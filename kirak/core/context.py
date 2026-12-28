# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Dispatch-pipeline context using ContextVars.

Two separate context systems exist deliberately:

  core/context.py (this file)
      Stores the FastAPI Request object so auth_dependency() can read the
      Bearer header and query params, and the resolved user dict for
      programmatic / script-mode callers that have no HTTP request.

  middleware/request_context.py
      Stores the request-ID UUID (X-Request-ID tracing), user_id for
      structured log lines, and current_user for WebSocket / background
      tasks that bypass the HTTP middleware layer.

ContextVars are asyncio-task-scoped: each request runs in its own task
copy and values never leak across requests without explicit cleanup.
"""
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Iterator, Optional
from fastapi import Request

# Stores the incoming FastAPI Request for the duration of one dispatch call.
_request_context: ContextVar[Optional[Request]] = ContextVar('request_context', default=None)

# Stores the resolved current-user dict for script-mode / programmatic dispatch.
_user_context: ContextVar[Optional[dict]] = ContextVar('user_context', default=None)


def set_request_context(request: Request) -> Token:
    return _request_context.set(request)


def reset_request_context(token: Token) -> None:
    _request_context.reset(token)


def get_request_context() -> Optional[Request]:
    return _request_context.get()


def set_user_context(user: Optional[dict]) -> Token:
    return _user_context.set(user)


def reset_user_context(token: Token) -> None:
    _user_context.reset(token)


def get_user_context() -> Optional[dict]:
    return _user_context.get()


@contextmanager
def user_context(user: Optional[dict]) -> Iterator[None]:
    """Run the enclosed Kirak calls as `user`, then restore the previous identity, also on error.

    Without a request (a script, a hook, a job, a tool inside an agent run) dispatch takes the
    caller from here; set_user_context alone would leave `user` in place for the rest of the task.
    """
    token = _user_context.set(user)
    try:
        yield
    finally:
        _user_context.reset(token)


def _identity_key(user: dict) -> tuple:
    user_id = user.get("user_id") or user.get("id")
    return (None if user_id is None else str(user_id), user.get("role") or "guest")


def with_added_claims(caller: dict, preset: Optional[dict]) -> dict:
    """Inside a request: the request's caller, plus the keys code added with user_context() for
    this same user and role (a team_id a row rule reads). An identity of another user or role
    is ignored, so a request never acts as someone else; as_system() is the one override."""
    if not isinstance(caller, dict) or not isinstance(preset, dict):
        return caller
    if _identity_key(preset) != _identity_key(caller):
        return caller
    return {**caller, **preset}


# Kirak's own identity: it bypasses field-level security and appears in the access rules of
# Kirak's internal models. No credential can carry it; only Kirak's code sets it, through as_system().
SYSTEM_USER = {"role": "system", "user_id": None, "token": None}


def as_system():
    """Run the enclosed Kirak calls as system, then restore the previous identity, also on error.

    For work no caller can do itself: before anyone is signed in (login, registration), on
    secrets only system may read or write (password hashes, token hashes, TOTP secrets), for
    gateway-confirmed writes, and in background jobs. Keep the block to those calls, so
    hooks and the caller's later calls do not run as system.
    """
    return user_context(dict(SYSTEM_USER))

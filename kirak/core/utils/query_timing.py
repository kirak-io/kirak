# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Per-request DB-time accumulator, consumed by monitoring's after_<op> hook to
populate request_steps.db_duration_ms.

A per-request_id STACK of frames, not a single float, because nested dispatch
is real in this codebase: Payments' own operations call
payments._kirak.fetch/update/create(...) internally, which is a *different*
BaseModule (the CRUD engine) with its own before_<op>/after_<op> hooks firing
on the same request_id. A flat dict would have the nested call's before_hook
reset (wipe) whatever the outer operation had already accumulated, and its
after_hook would pop the entry entirely -- silently losing any DB time the
outer operation recorded before the nested call. Pushing/popping frames and
folding a popped frame's total into the new top of stack keeps both the
nested operation's own accurate total (its own request_steps row) and the
enclosing operation's total (which should include everything any nested call
did, the same way whole-operation duration_ms already does).

_RequestTimeStack is the shared mechanism; provider_timing.py's
provider-time accumulator is a second, independent instance of it (same
nested-dispatch exposure, wired into the same before_<op>/after_<op> pair).
"""

import time
from typing import Dict, List, Optional

from ...middleware.request_context import get_request_id

_STALE_ENTRY_SECONDS = 60.0


class RequestTimeStack:
    """A per-request_id stack of accumulator frames. One instance per
    concern (DB time, provider time, ...) -- each gets its own independent
    stacks/staleness tracking, never shared across concerns. Shared between
    query_timing.py and provider_timing.py -- not underscore-prefixed,
    despite being an implementation detail of this pair of modules, since it
    is deliberately imported across that one boundary."""

    def __init__(self) -> None:
        self._stacks: Dict[Optional[str], List[float]] = {}
        # When each request_id's stack was first created -- used only to
        # purge entries an operation abandoned by raising before its
        # after_<op> hook ever ran to pop them. Mirrors monitoring/hooks.py's
        # _step_starts/_STALE_ENTRY_SECONDS safety valve: an abandoned frame
        # doesn't corrupt a later operation's own reported total in the same
        # request (consume() always returns the popped frame's own total
        # before folding it into whatever's below), it just sits there --
        # purge it so a sustained failure rate can't grow this dict without
        # bound.
        self._started_at: Dict[Optional[str], float] = {}

    def _purge_stale(self, now: float) -> None:
        stale = [k for k, started in self._started_at.items() if now - started > _STALE_ENTRY_SECONDS]
        for key in stale:
            self._stacks.pop(key, None)
            self._started_at.pop(key, None)

    def reset(self) -> None:
        """Push a new frame. Using a stack (not a single float) is what makes
        nested dispatch safe: a nested call pushes its own frame and pops it
        back into this one, rather than clobbering it."""
        now = time.monotonic()
        key = get_request_id()
        if key not in self._stacks:
            self._started_at[key] = now
        self._stacks.setdefault(key, []).append(0.0)
        self._purge_stale(now)

    def record(self, elapsed_ms: float) -> None:
        """Add to the innermost (currently active) frame."""
        stack = self._stacks.setdefault(get_request_id(), [0.0])
        stack[-1] += elapsed_ms

    def consume(self) -> float:
        """Pop this operation's own frame and return its total -- but first
        fold that total into the new top of stack (the enclosing operation's
        frame, if any), so a parent dispatch's own eventual consume() still
        sees everything its nested calls did. 0.0 (not None) when nothing ran
        or the stack is already empty -- zero time is a real, valid answer,
        not a missing one."""
        key = get_request_id()
        stack = self._stacks.get(key)
        if not stack:
            return 0.0
        total = stack.pop()
        if stack:
            stack[-1] += total
        else:
            self._stacks.pop(key, None)
            self._started_at.pop(key, None)
        return total

    def peek(self) -> float:
        """Read the innermost frame's current total without popping it."""
        stack = self._stacks.get(get_request_id())
        return stack[-1] if stack else 0.0


_db_time = RequestTimeStack()

reset_db_time = _db_time.reset
record_db_time = _db_time.record
consume_db_time = _db_time.consume
peek_db_time = _db_time.peek

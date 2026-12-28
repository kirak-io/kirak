# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Per-request provider-call-time accumulator, consumed by monitoring's
after_<op> hook to populate request_steps.provider_duration_ms.

Wired into the same before_<op>/after_<op> pair as query_timing.py's DB-time
accumulator, so it is exposed to the identical nested-dispatch problem (a
provider's own internal _kirak_* calls, or in principle one module
dispatching into another) and uses the same _RequestTimeStack fix -- see
query_timing.py's module docstring for the full nested-dispatch reasoning.

No kind/label parameter: consume_provider_time() is read inside the same
after_hook that already knows the step's module/step labels, so the
accumulator itself never needs to know which module drove it -- exactly like
record_db_time().
"""

from .query_timing import RequestTimeStack, peek_db_time

_provider_time = RequestTimeStack()

reset_provider_time = _provider_time.reset
consume_provider_time = _provider_time.consume


def record_provider_time(elapsed_ms: float) -> None:
    _provider_time.record(elapsed_ms)


def time_provider_call(elapsed_ms: float, db_before_ms: float) -> None:
    """Called by TimedProviderMixin's wrapper after a provider method
    returns. Nets out any DB time the call made internally (providers route
    their own domain data through the CRUD engine via _kirak_* helpers, which
    themselves go through UnifiedCursor and get counted into db_duration_ms)
    so provider_duration_ms represents the provider call minus any DB time
    nested inside it, not a superset of it; otherwise db_duration_ms and
    provider_duration_ms would overlap.

    db_before_ms is peek_db_time() captured by the caller immediately before
    the provider method ran; this function reads the current value itself as
    "after". The max(0.0, ...) floor is defensive, not load-bearing: the DB
    stack only ever grows within one operation until its final consume, so
    db_during_ms cannot exceed elapsed_ms in practice -- kept so a future
    change to the accumulator's semantics fails safe (a clamped 0) instead of
    a nonsensical negative number reaching enqueue_step.
    """
    db_during_ms = peek_db_time() - db_before_ms
    record_provider_time(max(0.0, elapsed_ms - db_during_ms))

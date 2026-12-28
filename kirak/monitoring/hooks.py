# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Step-level timing hooks -- registers before_<op>/after_<op> pairs on every
model, plus every other single-purpose module's own operations, so
request_steps gets whole-operation timing (no sub-step tracing), subject to
sample_rate and slow_request_threshold_ms.
"""

import hashlib
import time
from typing import Any, Dict, Optional, Tuple

from ..middleware.request_context import get_request_id
from ..core.utils.query_cache import consume_cache_status
from ..core.utils.query_timing import reset_db_time, consume_db_time
from ..core.utils.provider_timing import reset_provider_time, consume_provider_time

# Matches CrudEngine.operations (Dict keys minus the leading underscore) --
# "graphql" is dispatched with a literal model_name="graphql", never a real
# entry in kirak.models, so looping over kirak.models already excludes it.
_CRUD_OPERATIONS = (
    "fetch", "create", "update", "delete", "destroy",
    "upsert", "search", "count", "exists", "restore",
)

# before_<op> and after_<op> are two SEPARATE BaseModule.run_hooks() calls,
# and run_hooks wraps each async hook in its own asyncio.wait_for() --
# i.e. its own Task. asyncio.Task copies the current context on creation, so
# a ContextVar set inside before_hook's task is invisible to after_hook's
# task. A plain dict doesn't have that problem (mutating it is visible from
# any task that holds a reference), so step-start times live here instead.
_step_starts: Dict[Tuple[Optional[str], str, str], float] = {}

# Safety valve: if an operation raises, after_<op> never runs and never pops
# its entry. Any legitimate operation finishing in under a minute is normal;
# anything still sitting here longer than that is an orphaned entry from a
# failed operation, not a slow-but-successful one -- purge it so a sustained
# failure rate can't grow this dict without bound.
_STALE_ENTRY_SECONDS = 60.0


def _step_key(
    request_id: Optional[str], model_name: str, operation: str
) -> Tuple[Optional[str], str, str]:
    # asyncio.current_task() is NOT a usable fallback for the request_id-less
    # case: before_<op> and after_<op> are two separate run_hooks() calls,
    # each wrapping this hook in its OWN asyncio.wait_for()-created task, so
    # "current task" differs between the two calls just as much as a
    # ContextVar would (see the module docstring). Concurrent script-mode
    # dispatches of the same model+operation with no request_id share one
    # slot and can clobber each other's timing -- a narrow, accepted v1 gap,
    # since there is no other stable identifier available at this layer.
    return (request_id, model_name, operation)


def _purge_stale_entries(now: float) -> None:
    stale = [key for key, started_at in _step_starts.items() if now - started_at > _STALE_ENTRY_SECONDS]
    for key in stale:
        _step_starts.pop(key, None)


def _sampled_in(request_id: Optional[str], sample_rate: float) -> bool:
    """Deterministic per-request_id sampling decision.

    Hashing on request_id (not a fresh random draw per hook call) means every
    step within one request samples in or out together -- never a partial
    trace with some steps present and others missing.
    """
    if not request_id:
        # Script-mode dispatch() has no HTTP request, so no stable key to
        # hash against. These are rare enough that recording them
        # unconditionally doesn't threaten the write-volume goal sample_rate
        # exists to protect.
        return True
    digest = hashlib.md5(request_id.encode(), usedforsecurity=False).hexdigest()
    return int(digest, 16) % 10_000 < sample_rate * 10_000


def _build_step_hook_pair(monitoring: Any, module_label: str, operation: str):
    """Build one before_<op>/after_<op> timing pair. Shared by CRUD models
    and every other single-purpose module: both go through the identical
    BaseModule.dispatch()/run_hooks() before/after cycle, so the timing
    capture itself never differs -- only which hook registry .hook() ends up
    attached to (kirak.on(model) vs module.hook(...)) differs per caller."""

    async def before_hook(payload, _model=module_label, _op=operation):
        now = time.perf_counter()
        key = _step_key(get_request_id(), _model, _op)
        _step_starts[key] = now
        _purge_stale_entries(now)
        reset_db_time()
        reset_provider_time()
        return None

    async def after_hook(payload, _model=module_label, _op=operation):
        key = _step_key(get_request_id(), _model, _op)
        start = _step_starts.pop(key, None)
        # Drained unconditionally, independent of the start/step-timing
        # dict above - a request whose step timing was never recorded
        # (start is None) would otherwise leave this entry sitting in
        # query_cache._cache_status until its own stale-purge fires,
        # risking a leak into whatever operation runs next in this task.
        # db/provider time are stack-based (see query_timing.py) and pop
        # their own frame regardless, for the identical reason.
        cache_status = consume_cache_status()
        db_duration_ms = consume_db_time()
        provider_duration_ms = consume_provider_time()
        if start is None:
            return None  # before_hook's entry was never set, or already purged as stale

        duration_ms = (time.perf_counter() - start) * 1000
        request_id = get_request_id()
        sample_rate = monitoring.config.sample_rate
        threshold_ms = monitoring.config.slow_request_threshold_ms

        if _sampled_in(request_id, sample_rate) or duration_ms >= threshold_ms:
            monitoring.enqueue_step({
                "request_id": request_id, "module": _model, "step": _op,
                "duration_ms": duration_ms, "status": "success",
                "cache_status": cache_status,
                "db_duration_ms": db_duration_ms,
                "provider_duration_ms": provider_duration_ms,
            })
        return None

    return before_hook, after_hook


def register_step_hooks(kirak: Any, monitoring: Any) -> int:
    """Register a before_<op>/after_<op> timing pair for every model and
    CRUD operation, then do the same for every other enabled single-purpose
    module (see _register_module_step_hooks). Called from
    MonitoringModule.start(). Returns the number of hook pairs registered."""
    registered = 0

    for model_name in kirak.models:
        for operation in _CRUD_OPERATIONS:
            before_hook, after_hook = _build_step_hook_pair(monitoring, model_name, operation)
            kirak.on(model_name).hook("before_" + operation)(before_hook)
            kirak.on(model_name).hook("after_" + operation)(after_hook)
            registered += 1

    registered += _register_module_step_hooks(kirak, monitoring)
    return registered


def _register_module_step_hooks(kirak: Any, monitoring: Any) -> int:
    """Same before_<op>/after_<op> timing as CRUD, for the other
    single-purpose modules (Payments, Notifications, Storage, AI, ...).

    Every BaseModule subclass already runs the identical before_/after_
    hook cycle around every operation via dispatch() (base_module.py) --
    CRUD models were the only ones getting timed not because they are
    special, but because kirak.on() only ever reaches the CRUD engine's own
    hook registry (kirak_instance.py's on() hardcodes
    self._crud_engine.on(...)). Each other module has its own, separate
    hook registry, reached through its own .hook() shorthand instead -- so
    this is a second registration pass, not one more kirak.on(...) call.

    Discovered generically off the always-enabled modules (auth) and
    kirak.enabled_modules, plus each module's own
    _default_model/operations (the same two attributes the .hook() shorthand
    itself requires -- see BaseModule.hook()), rather than a hardcoded
    module name list, so a future single-purpose module gets the same
    timing for free the moment it follows the convention every existing one
    already does. A module with no operations dict (e.g. Scheduler, which is
    worker/queue-driven and never calls dispatch()) has nothing to time and
    is skipped, not an error.
    """
    from ..catalog import specs

    # Auth is always on, so kirak.json never lists it in "modules": add it here or its
    # operations (register, login, ...) are never timed.
    always_on = [spec.name for spec in specs.MODULES if spec.always_enabled]
    slugs = dict.fromkeys(always_on + list(getattr(kirak, "enabled_modules", None) or ()))
    registered = 0
    for slug in slugs:
        if slug == monitoring.slug:
            continue
        module = getattr(kirak, slug, None)
        if module is None:
            continue
        if not getattr(module, "_default_model", None) or not getattr(module, "operations", None):
            continue

        for op_name in module.operations:
            operation = op_name[1:]  # strip the single leading "_" dispatch() itself adds
            before_hook, after_hook = _build_step_hook_pair(monitoring, module.slug, operation)
            module.hook("before_" + operation)(before_hook)
            module.hook("after_" + operation)(after_hook)
            registered += 1

    return registered

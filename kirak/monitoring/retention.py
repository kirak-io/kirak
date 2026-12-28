# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Retention job -- deletes rows older than retention_days (audit events older
than audit_retention_days), then enforces
max_db_size_mb as a safety valve if the time-based delete alone isn't
enough (storage.py's enforce_size_cap). Reuses the scheduler's cron/retry
infrastructure when available instead of inventing a second one; falls
back to a plain daily asyncio interval loop when 'scheduler' isn't enabled.
"""

import asyncio
import logging
import time
from typing import Any

logger = logging.getLogger("kirak.monitoring.retention")

_SECONDS_PER_DAY = 24 * 60 * 60
_RETENTION_INTERVAL_SECONDS = _SECONDS_PER_DAY


async def run_retention(monitoring: Any) -> None:
    now = time.time()
    cutoff_ts = now - monitoring.config.retention_days * _SECONDS_PER_DAY
    audit_cutoff_ts = now - monitoring.config.audit_retention_days * _SECONDS_PER_DAY
    await monitoring._storage.delete_older_than(cutoff_ts, audit_cutoff_ts=audit_cutoff_ts)
    await monitoring._storage.enforce_size_cap(monitoring.config.max_db_size_mb)


async def _retention_interval_loop(monitoring: Any) -> None:
    # Run first, then wait: sleeping first meant a process restarted more often
    # than daily (deploys, autoscaling, dev) never pruned at all.
    while True:
        try:
            await run_retention(monitoring)
        except Exception:
            # One failed run must not end the loop (it would never run again).
            logger.exception("Monitoring retention failed; retrying in 24 h")
        await asyncio.sleep(_RETENTION_INTERVAL_SECONDS)


def register_retention(kirak: Any, monitoring: Any) -> None:
    """Called from MonitoringModule.start(). Registering a cron job doesn't
    require the scheduler worker to already be running -- registration only
    populates the cron registry -- but the worker DOES need to start at
    some point for the job to ever fire. That's why this checks the
    effective enabled-modules list (kirak.enabled_modules, mirrored onto
    the Kirak facade in kirak_instance.py) rather than the static kirak.json
    declaration (kirak.manifest.modules): those two can diverge when a
    caller overrides modules= explicitly, and checking the static list
    would silently register a cron job that never runs. Falls back to
    manifest.modules if enabled_modules isn't set (e.g. a MonitoringModule
    constructed directly, outside create_kirak_app()'s lifespan)."""
    effective_modules = getattr(kirak, "enabled_modules", None)
    if effective_modules is None:
        effective_modules = kirak.manifest.modules

    if "scheduler" in effective_modules:
        @kirak.scheduler.cron("0 3 * * *")
        async def monitoring_retention(payload: dict) -> None:
            await run_retention(monitoring)
    else:
        monitoring._retention_task = asyncio.create_task(_retention_interval_loop(monitoring))

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Deleting a closed account's data once its window (auth.account_close_window) is over.

    sweep (nightly): users whose purge_at has passed
      -> the app's purge_account hooks      (its own tables)
      -> every enabled module's purge_account
      -> the auth rows, the users row last

A step that fails leaves the users row, so the next sweep repeats the whole purge; every
step deletes by user id and is safe to repeat. Runs as a scheduler cron when the scheduler is
enabled, else on an asyncio loop.
"""
import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any, List, Optional, Tuple

from kirak.core.base_module import BaseModule
from kirak.core.builtin_models import TENANT_MEMBERS_MODEL, tenant_models
from kirak.core.context import as_system
from kirak.monitoring.audit import emit_audit_event
from kirak.core.runtime import request_bound

# Daily at 04:00 UTC, after monitoring retention (03:00) and the scheduler's history cleanup (03:30).
PURGE_CRON = "0 4 * * *"
PURGE_TASK = "auth_account_purge"
PURGE_INTERVAL_SECONDS = 24 * 60 * 60
# Users read per query; a sweep reads batches until none is due.
PURGE_BATCH = 100
# Accounts one scheduler run purges: a batch, so a run fits its job timeout and a tick's budget
PURGE_RUN_LIMIT = PURGE_BATCH
# A run that left accounts due enqueues its continuation this many seconds later
PURGE_CONTINUE_SECONDS = 60
# auth tables keyed by user_id; users goes last, on its own.
_AUTH_TABLES = ("auth_tokens", "auth_social", "auth_mfa", "auth_mfa_backup_codes", "auth_codes",
                "auth_oauth_grants")

logger = logging.getLogger("kirak.auth.account_purge")


def enabled_modules(auth: Any) -> List[BaseModule]:
    """The optional modules this app runs (kirak.json modules), loaded."""
    kirak = auth.kirak
    names = getattr(kirak, "enabled_modules", None)
    if names is None:
        names = getattr(getattr(kirak, "manifest", None), "modules", None) or []
    modules = []
    for name in names:
        module = getattr(kirak, name, None)
        if isinstance(module, BaseModule):
            modules.append(module)
    return modules


async def purge_account(auth: Any, user_id: Any) -> None:
    """Delete everything Kirak holds for the user. Raises when a step fails; nothing after it runs."""
    with as_system():
        rows = (await auth.kirak.fetch("users", {"id": user_id}, limit=1)).get("data") or []
    if not rows:
        return
    await auth.run_hooks(auth.model_name, "purge_account", {"user_id": user_id}, None, propagate_errors=True)
    for module in enabled_modules(auth):
        with as_system():
            await module.purge_account(user_id)
        emit_audit_event(f"{module.slug}.account_purged", metadata={"user_id": str(user_id)})

    with as_system():
        for table in _AUTH_TABLES:
            await auth.kirak.destroy(table, {"user_id": user_id})
        # The membership table exists only in an app with tenant models.
        if tenant_models(auth.kirak.models):
            await auth.kirak.destroy(TENANT_MEMBERS_MODEL, {"user_id": user_id})
        # Sign-in codes carry no user_id: they are found by where they were sent.
        for destination in (rows[0].get("phone_number"), (rows[0].get("email") or "").lower()):
            if destination:
                await auth.kirak.destroy("auth_codes", {"destination": destination})
        await auth.kirak.destroy("users", {"id": user_id})
    emit_audit_event("auth.account_purged", metadata={"user_id": str(user_id)})


async def purge_due_accounts(auth: Any) -> int:
    """Purge every closed account whose purge_at has passed, in batches; returns how many were
    purged. One that fails is skipped for the rest of this sweep and stays due for the next."""
    purged, _more = await _purge_run(auth, limit=None)
    return purged


async def _purge_run(auth: Any, limit: Optional[int]) -> Tuple[int, bool]:
    """Purge due accounts, stopping after limit accounts attempted (None: no cap). Returns
    (purged, more): more is True when the cap stopped the run with accounts still due."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    purged, failed = 0, []
    while True:
        filters = {"closed_at__is_not_null": True, "purge_at__lte": now}
        if failed:
            filters["id__not_in"] = failed
        with as_system():
            due = (await auth.kirak.fetch("users", filters, limit=PURGE_BATCH)).get("data") or []
        for user in due:
            if limit is not None and purged + len(failed) >= limit:
                return purged, True
            try:
                await purge_account(auth, user["id"])
                purged += 1
            except Exception:
                failed.append(user["id"])
                logger.exception("Purging closed account %s failed; retrying at the next sweep", user["id"])
        if len(due) < PURGE_BATCH:
            return purged, False


async def _purge_loop(auth: Any) -> None:
    while True:
        try:
            await purge_due_accounts(auth)
        except Exception:
            logger.exception("Account purge sweep failed; retrying in 24 h")
        await asyncio.sleep(PURGE_INTERVAL_SECONDS)


def start_account_purge(auth: Any, modules: List[str]) -> None:
    """Called from the app's startup, before the scheduler starts. Reuses the scheduler's cron
    when it is enabled (one worker runs it), else runs a loop in this process."""
    if "scheduler" in modules:
        @auth.kirak.scheduler.cron(PURGE_CRON, name=PURGE_TASK)
        async def auth_account_purge(payload: dict) -> None:
            purged, more = await _purge_run(auth, PURGE_RUN_LIMIT)
            # Chain only with progress: accounts that fail every time must not keep the chain going
            if more and purged:
                await auth.kirak.scheduler.enqueue({
                    "task": PURGE_TASK,
                    "payload": {},
                    "run_at": int(time.time()) + PURGE_CONTINUE_SECONDS,
                    "_skip_registry_check": True,
                })
        return
    if request_bound():
        # The process could stop mid-sweep
        logger.warning("Closed accounts are not purged: this process runs only per request, and the "
                       "scheduler module is off")
        return
    auth._purge_task = asyncio.create_task(_purge_loop(auth))


async def stop_account_purge(auth: Any) -> None:
    task = getattr(auth, "_purge_task", None)
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    auth._purge_task = None

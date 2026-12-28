# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Re-encrypting every stored secret with the first key of KIRAK_AUTH_ENCRYPTION_KEYS, so an old
(for example compromised) key can be removed from the keyring. Started on demand (rotate_keys);
it stops by itself when no row uses an old key.

    batch (each table): rows whose key_id is an old key that is still in the keyring
      -> decrypts: sealed again with the first key; the write checks the row did not change
      -> does not decrypt (edited or moved): the value is cleared (integrations: needs_reauth)
    a batch found rows -> the next batch after pause_seconds (a scheduler job, else this process)
    none found         -> one log line naming the keys that can be removed

It keeps no cursor, so a restart is harmless: the next run selects what is left. Rows sealed
with a key missing from the keyring are never touched, because adding the key back restores
them; they are reported when the run ends.
"""
import asyncio
import logging
import time
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from kirak.core import crypto
from kirak.core.context import as_system
from kirak.core.exceptions import KirakException
from kirak.core.runtime import request_bound
from kirak.monitoring.audit import emit_audit_event

ROTATE_TASK = "auth_rotate_keys"
DEFAULT_BATCH_SIZE = 100
MAX_BATCH_SIZE = 1000  # a model's default max_limit: a larger fetch is cut to it
MAX_PAUSE_SECONDS = 3600
CLEARED_REASON = "credentials_unreadable"
INTEGRATIONS_MODEL = "integration_connections"
# Auth tables with one encrypted column each, sealed with the user id as AAD.
_AUTH_COLUMNS = {"auth_social": "extra_data", "auth_mfa": "totp_secret"}
REKEYED, CLEARED, SKIPPED = "rekeyed", "cleared", "skipped"

logger = logging.getLogger("kirak.auth.key_rotation")


def old_key_ids() -> List[str]:
    """The keyring's keys that no longer encrypt."""
    return crypto.key_ids()[1:]


def _models(auth: Any) -> List[str]:
    models = list(_AUTH_COLUMNS)
    if "integrations" in (getattr(auth.kirak, "enabled_modules", None) or []):
        models.append(INTEGRATIONS_MODEL)
    return models


async def _update(kirak: Any, model: str, where: Dict[str, Any], data: Dict[str, Any]) -> bool:
    """One conditional write; False when the row changed since it was read."""
    with as_system():
        result = await kirak.update(model, where, data)
    return int((result.get("data") or {}).get("updated_count") or 0) == 1


def _decrypts(token: str, aad: str) -> Optional[Dict[str, Any]]:
    """The value, or None when its key is in the keyring and it still does not decrypt (edited or
    moved). A key missing from the keyring raises: that row is the operator's to restore."""
    try:
        return crypto.decrypt(token, aad)
    except KirakException as exc:
        if exc.code != crypto.KEY_UNKNOWN or not crypto.key_known(token):
            raise
        return None


async def _rotate_auth_row(kirak: Any, model: str, row: Dict[str, Any]) -> str:
    column = _AUTH_COLUMNS[model]
    token = row.get(column) or ""
    if not token:
        # A value removed without its key_id (disable_mfa): nothing to seal again.
        changed = await _update(kirak, model, {"id": row["id"], "key_id": row["key_id"]}, {"key_id": ""})
        return REKEYED if changed else SKIPPED
    aad = str(row["user_id"])
    value = _decrypts(token, aad)
    where = {"id": row["id"], column: token}
    if value is None:
        if not await _update(kirak, model, where, {column: "", "key_id": ""}):
            return SKIPPED
        emit_audit_event("auth.encrypted_value_cleared", actor_id=str(row["user_id"]),
                         metadata={"table": model, "row_id": row["id"], "reason": CLEARED_REASON})
        return CLEARED
    sealed = crypto.encrypt(value, aad)
    changed = await _update(kirak, model, where, {column: sealed, "key_id": crypto.key_id_of(sealed)})
    return REKEYED if changed else SKIPPED


async def _rotate_integration_row(auth: Any, row: Dict[str, Any]) -> str:
    from kirak.integrations import refresh, store

    kirak = auth.kirak
    where = {"id": row["id"], "version": row["version"]}
    value = _decrypts(row.get("credentials") or "", store.row_aad(row))
    if value is None:
        changed = await _update(kirak, INTEGRATIONS_MODEL, where, {
            "credentials": "", "key_id": "", "status": "needs_reauth", "last_error": CLEARED_REASON,
            "version": row["version"] + 1,
        })
        if not changed:
            return SKIPPED
        # The audit event and after_reauth_needed hook every reauthorization sends
        await refresh.mark_needs_reauth(kirak.integrations, SimpleNamespace(name=row["integration"]), row,
                                        CLEARED_REASON)
        return CLEARED
    sealed = store.sealed(value, row["user_id"], row["integration"], row.get("account_id") or "",
                          row.get("connection_values") or {})
    changed = await _update(kirak, INTEGRATIONS_MODEL, where, {**sealed, "version": row["version"] + 1})
    return REKEYED if changed else SKIPPED


async def _rotate_row(auth: Any, model: str, row: Dict[str, Any]) -> str:
    try:
        if model == INTEGRATIONS_MODEL:
            return await _rotate_integration_row(auth, row)
        return await _rotate_auth_row(auth.kirak, model, row)
    except KirakException as exc:
        if exc.code != crypto.KEY_UNKNOWN:
            raise
        # Its key_id names a key in the keyring, but the ciphertext names one that is not.
        return SKIPPED


async def rotate_batch(auth: Any, batch_size: int) -> Dict[str, int]:
    """One batch from each table. found: rows still on an old key when the batch started."""
    counts = {"found": 0, REKEYED: 0, CLEARED: 0, SKIPPED: 0}
    old = old_key_ids()
    if not old:
        return counts
    for model in _models(auth):
        with as_system():
            rows = (await auth.kirak.fetch(model, {"key_id__in": old}, limit=batch_size)).get("data") or []
        counts["found"] += len(rows)
        for row in rows:
            counts[await _rotate_row(auth, model, row)] += 1
    return counts


async def missing_key_ids(auth: Any) -> List[str]:
    """Key ids rows were sealed with that the keyring no longer has (sampled per table)."""
    known = crypto.key_ids() + [""]
    found = set()
    for model in _models(auth):
        with as_system():
            rows = (await auth.kirak.fetch(model, {"key_id__not_in": known}, limit=MAX_BATCH_SIZE)).get("data") or []
        found.update(row["key_id"] for row in rows if row.get("key_id"))
    return sorted(found)


async def finish(auth: Any, totals: Dict[str, int]) -> None:
    logger.info("Key rotation finished: %d values re-encrypted, %d unreadable values cleared. Keys no rows "
                "use now: %s; remove them from %s.", totals.get(REKEYED, 0), totals.get(CLEARED, 0),
                ", ".join(old_key_ids()) or "none", crypto.KEYS_ENV)
    missing = await missing_key_ids(auth)
    if missing:
        logger.warning("Some rows are sealed with keys that are not in %s (%s): they cannot be read until "
                       "those keys are added back.", crypto.KEYS_ENV, ", ".join(missing))


def _add(totals: Dict[str, int], counts: Dict[str, int]) -> Dict[str, int]:
    return {key: totals.get(key, 0) + counts.get(key, 0) for key in (REKEYED, CLEARED)}


def _stalled(counts: Dict[str, int]) -> bool:
    """Rows were found but none could be written: stop instead of reading them again forever."""
    if counts[REKEYED] or counts[CLEARED]:
        return False
    logger.warning("Key rotation stopped: %d rows on old keys could not be updated (changed during the run, "
                   "or sealed with a key missing from %s). Run rotate_keys again.", counts[SKIPPED],
                   crypto.KEYS_ENV)
    return True


async def _run_job(auth: Any, payload: Dict[str, Any]) -> None:
    """One scheduler job: a batch, then the next job or the end of the run."""
    counts = await rotate_batch(auth, payload["batch_size"])
    totals = _add(payload.get("totals") or {}, counts)
    if not counts["found"]:
        await finish(auth, totals)
        return
    if _stalled(counts):
        return
    await enqueue(auth, payload["batch_size"], payload["pause_seconds"], totals,
                  run_at=int(time.time()) + payload["pause_seconds"])


async def _run_loop(auth: Any, batch_size: int, pause_seconds: int) -> None:
    totals: Dict[str, int] = {}
    try:
        while True:
            counts = await rotate_batch(auth, batch_size)
            totals = _add(totals, counts)
            if not counts["found"]:
                await finish(auth, totals)
                return
            if _stalled(counts):
                return
            await asyncio.sleep(pause_seconds)
    except Exception:
        logger.exception("Key rotation failed; run rotate_keys again to continue")


async def enqueue(auth: Any, batch_size: int, pause_seconds: int, totals: Dict[str, int],
                  run_at: Optional[int] = None) -> None:
    payload = {"batch_size": batch_size, "pause_seconds": pause_seconds, "totals": totals}
    await auth.kirak.scheduler.enqueue({"task": ROTATE_TASK, "payload": payload, "run_at": run_at})


def register_task(auth: Any, modules: List[str]) -> None:
    """Called from the app's startup, before the scheduler starts, so every worker can run the
    rotation's jobs. Nothing is enqueued until rotate_keys is called."""
    if "scheduler" not in modules:
        return

    @auth.kirak.scheduler.task(ROTATE_TASK, run_as="system")
    async def auth_rotate_keys(payload: dict) -> None:
        await _run_job(auth, payload)


async def start(auth: Any, batch_size: int, pause_seconds: int) -> str:
    """Start a run: "scheduler" or "process". Raises when this process cannot run one."""
    if "scheduler" in (getattr(auth.kirak, "enabled_modules", None) or []):
        await enqueue(auth, batch_size, pause_seconds, {})
        return "scheduler"
    if request_bound():
        raise KirakException("This process runs only per request, so it cannot rotate keys in the background: "
                             "enable the scheduler module", code="KEY_ROTATION_UNAVAILABLE", status_code=409)
    task = getattr(auth, "_rotation_task", None)
    if task is None or task.done():
        auth._rotation_task = asyncio.create_task(_run_loop(auth, batch_size, pause_seconds))
    return "process"


async def stop(auth: Any) -> None:
    task: Optional[asyncio.Task] = getattr(auth, "_rotation_task", None)
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    auth._rotation_task = None

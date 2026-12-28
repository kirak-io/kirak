# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""rotate_keys is admin or system only, checks its batch settings, and starts a run on the
scheduler when it is enabled."""
import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from kirak.auth.operations.rotate_keys import _rotate_keys
from kirak.auth.utils import key_rotation
from kirak.core import crypto, runtime
from kirak.core.exceptions import KirakException, PermissionDenied, ValidationError

ADMIN = {"user_id": 1, "role": "admin"}


def _keyring(monkeypatch, *keys: bytes) -> None:
    monkeypatch.setenv(crypto.KEYS_ENV, ",".join(base64.b64encode(key).decode() for key in keys))


def _auth(modules):
    scheduler = SimpleNamespace(enqueue=AsyncMock())
    return SimpleNamespace(kirak=SimpleNamespace(enabled_modules=modules, scheduler=scheduler), _rotation_task=None)


async def test_a_user_cannot_start_it(monkeypatch):
    _keyring(monkeypatch, b"N" * 32, b"O" * 32)
    with pytest.raises(PermissionDenied):
        await _rotate_keys(_auth([]), "auth", {"_kirak_caller": {"user_id": 2, "role": "user"}})


@pytest.mark.parametrize("params", [{"batch_size": 0}, {"batch_size": 1001}, {"batch_size": "50"},
                                    {"pause_seconds": -1}, {"pause_seconds": True}])
async def test_batch_settings_are_checked(monkeypatch, params):
    _keyring(monkeypatch, b"N" * 32, b"O" * 32)
    with pytest.raises(ValidationError):
        await _rotate_keys(_auth([]), "auth", {**params, "_kirak_caller": ADMIN})


async def test_one_key_means_nothing_to_rotate(monkeypatch):
    _keyring(monkeypatch, b"N" * 32)
    auth = _auth(["scheduler"])
    result = await _rotate_keys(auth, "auth", {"_kirak_caller": ADMIN})
    assert result["data"]["started"] is False
    auth.kirak.scheduler.enqueue.assert_not_called()


async def test_the_scheduler_runs_it(monkeypatch):
    _keyring(monkeypatch, b"N" * 32, b"O" * 32)
    auth = _auth(["scheduler"])
    result = await _rotate_keys(auth, "auth", {"batch_size": 500, "pause_seconds": 2, "_kirak_caller": ADMIN})
    assert result["statusCode"] == 202
    assert result["data"] == {"started": True, "runs_on": "scheduler", "old_key_ids": [crypto.key_id(b"O" * 32)]}
    job = auth.kirak.scheduler.enqueue.call_args.args[0]
    assert job["task"] == key_rotation.ROTATE_TASK
    assert job["payload"] == {"batch_size": 500, "pause_seconds": 2, "totals": {}}


async def test_a_request_bound_process_without_scheduler_refuses(monkeypatch):
    _keyring(monkeypatch, b"N" * 32, b"O" * 32)
    monkeypatch.setattr(runtime, "_request_bound", True)
    with pytest.raises(KirakException) as ei:
        await _rotate_keys(_auth([]), "auth", {"_kirak_caller": ADMIN})
    assert ei.value.code == "KEY_ROTATION_UNAVAILABLE"


async def test_a_job_enqueues_the_next_until_none_are_left(monkeypatch):
    _keyring(monkeypatch, b"N" * 32, b"O" * 32)
    auth = _auth(["scheduler"])
    batches = iter([{"found": 3, "rekeyed": 3, "cleared": 0, "skipped": 0},
                    {"found": 0, "rekeyed": 0, "cleared": 0, "skipped": 0}])
    monkeypatch.setattr(key_rotation, "rotate_batch", AsyncMock(side_effect=lambda *_: next(batches)))
    monkeypatch.setattr(key_rotation, "missing_key_ids", AsyncMock(return_value=[]))
    payload = {"batch_size": 3, "pause_seconds": 0, "totals": {}}

    await key_rotation._run_job(auth, payload)
    next_payload = auth.kirak.scheduler.enqueue.call_args.args[0]["payload"]
    assert next_payload["totals"] == {"rekeyed": 3, "cleared": 0}

    await key_rotation._run_job(auth, next_payload)
    assert auth.kirak.scheduler.enqueue.call_count == 1


async def test_a_job_that_changes_nothing_stops(monkeypatch):
    _keyring(monkeypatch, b"N" * 32, b"O" * 32)
    auth = _auth(["scheduler"])
    monkeypatch.setattr(key_rotation, "rotate_batch", AsyncMock(
        return_value={"found": 2, "rekeyed": 0, "cleared": 0, "skipped": 2}))
    await key_rotation._run_job(auth, {"batch_size": 2, "pause_seconds": 0, "totals": {}})
    auth.kirak.scheduler.enqueue.assert_not_called()

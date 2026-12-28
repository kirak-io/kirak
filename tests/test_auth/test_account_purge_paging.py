# SPDX-License-Identifier: Apache-2.0
"""Account purge paging: a scheduled run purges one capped batch and chains the rest."""
from __future__ import annotations

import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from kirak.auth.utils import account_purge
from kirak.auth.utils.account_purge import (
    PURGE_CONTINUE_SECONDS, PURGE_CRON, PURGE_RUN_LIMIT, PURGE_TASK, purge_due_accounts,
)
from kirak.scheduler.scheduler import SchedulerModule


class _Kirak:
    def __init__(self, store, scheduler=None):
        self.store = store
        self.enabled_modules = []
        self.scheduler = scheduler

    async def fetch(self, table, where=None, **options):
        filters = {**(where or {}), **options}
        due = [
            u for u in self.store.values()
            if u["closed_at"] is not None
            and u["purge_at"] <= filters["purge_at__lte"]
            and u["id"] not in filters.get("id__not_in", [])
        ]
        return {"data": due[: filters["limit"]]}


def _auth(count, scheduler=None):
    store = {
        i: {"id": i, "closed_at": datetime(2020, 1, 1), "purge_at": datetime(2020, 2, 1), "phone_number": None}
        for i in range(count)
    }
    return SimpleNamespace(kirak=_Kirak(store, scheduler), model_name="users"), store


@pytest.fixture
def purge(monkeypatch):
    """Replaces the per-account purge: it removes the user from the store, or fails for ids in fail_ids."""
    fail_ids = set()

    def install(store):
        async def fake_purge(auth, user_id):
            if user_id in fail_ids:
                raise RuntimeError("step failed")
            store.pop(user_id)

        monkeypatch.setattr(account_purge, "purge_account", fake_purge)
        return fail_ids

    return install


@pytest.fixture
def module():
    """A real scheduler, so the purge is registered exactly as it is in an app; only enqueue is replaced."""
    scheduler = SchedulerModule()
    scheduler.enqueue = AsyncMock(return_value={})
    return scheduler


def _scheduled_run(module, auth):
    account_purge.start_account_purge(auth, ["scheduler"])
    return module._registry[PURGE_TASK]


async def test_a_large_sweep_completes_across_capped_runs(purge):
    auth, store = _auth(250)
    purge(store)

    runs = []
    while True:
        purged, more = await account_purge._purge_run(auth, PURGE_RUN_LIMIT)
        runs.append((purged, more))
        if not more:
            break

    assert runs == [(100, True), (100, True), (50, False)]
    assert store == {}


async def test_an_unlimited_sweep_still_purges_everything(purge):
    auth, store = _auth(250)
    purge(store)

    assert await purge_due_accounts(auth) == 250
    assert store == {}


async def test_the_purge_is_registered_at_its_slot(module):
    auth, _ = _auth(0, scheduler=module)

    account_purge.start_account_purge(auth, ["scheduler"])

    expression, _func = module._cron_registry[PURGE_TASK]
    assert expression == PURGE_CRON


async def test_a_scheduled_run_purges_one_batch_and_chains_the_rest(purge, module):
    auth, store = _auth(150, scheduler=module)
    purge(store)
    run = _scheduled_run(module, auth)

    before = int(time.time())
    await run({})

    assert len(store) == 50
    enqueued = module.enqueue.await_args.args[0]
    assert enqueued["task"] == PURGE_TASK
    assert before + PURGE_CONTINUE_SECONDS <= enqueued["run_at"] <= int(time.time()) + PURGE_CONTINUE_SECONDS


async def test_a_scheduled_run_does_not_chain_when_nothing_is_left(purge, module):
    auth, store = _auth(30, scheduler=module)
    purge(store)
    run = _scheduled_run(module, auth)

    await run({})

    assert store == {}
    module.enqueue.assert_not_awaited()


async def test_a_run_where_every_account_fails_does_not_chain(purge, module):
    auth, store = _auth(150, scheduler=module)
    fail_ids = purge(store)
    fail_ids.update(store)
    run = _scheduled_run(module, auth)

    await run({})

    assert len(store) == 150
    module.enqueue.assert_not_awaited()

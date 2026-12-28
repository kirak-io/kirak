# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Payments.prune_webhook_events: the webhook dedup table does not grow for ever."""
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from kirak.core.context import get_user_context
from kirak.core.exceptions import KirakException
from kirak.payments.payments import Payments


def _utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _module(deleted=3):
    module = Payments()
    seen = []

    async def destroy(model, where, **options):
        params = dict(where)
        seen.append((model, params, get_user_context()))
        return {"data": {"deleted_count": deleted}}

    module._kirak = AsyncMock()
    module._kirak.destroy = destroy
    return module, seen


class TestPruneWebhookEvents:
    async def test_deletes_records_older_than_the_cutoff_as_system(self):
        module, seen = _module()
        before = _utc_now()

        deleted = await module.prune_webhook_events(older_than_days=10)

        [(model, params, user)] = seen
        assert (model, list(params), user["role"]) == ("webhook_events", ["created_at__lt"], "system")
        cutoff = params["created_at__lt"]
        assert before - timedelta(days=10, seconds=5) < cutoff <= _utc_now() - timedelta(days=10)
        assert deleted == 3

    async def test_the_cutoff_is_naive_utc(self):
        """created_at is TIMESTAMP without a time zone; asyncpg refuses an aware value."""
        module, seen = _module()
        await module.prune_webhook_events()
        assert seen[0][1]["created_at__lt"].tzinfo is None

    async def test_the_default_keeps_thirty_days(self):
        module, seen = _module(deleted=0)
        assert await module.prune_webhook_events() == 0
        cutoff = seen[0][1]["created_at__lt"]
        assert abs((_utc_now() - cutoff) - timedelta(days=30)) < timedelta(seconds=5)

    async def test_less_than_a_week_is_refused(self):
        """Gateways retry for days; an event pruned too soon would be processed again."""
        module, seen = _module()
        with pytest.raises(KirakException) as exc:
            await module.prune_webhook_events(older_than_days=2)
        assert exc.value.code == "INVALID_PARAMS"
        assert seen == []

    async def test_the_caller_context_is_restored(self):
        module, _ = _module()
        await module.prune_webhook_events()
        assert (get_user_context() or {}).get("role") != "system"

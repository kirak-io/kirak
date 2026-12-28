# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import pytest
from unittest.mock import AsyncMock, MagicMock

from kirak.core.exceptions import KirakException
from kirak.notifications.inbox import NotificationInbox


class TestCreateBulk:
    async def test_success_returns_envelope(self):
        inbox = NotificationInbox.__new__(NotificationInbox)
        inbox.kirak = MagicMock()
        inbox.create = AsyncMock(return_value={"statusCode": 200, "status": "success", "data": {"id": 1}})
        result = await inbox.create_bulk({"user_ids": [1, 2], "notification_data": {"title": "hi", "message": "hi"}})
        assert result["status"] == "success"
        assert result["data"]["created_count"] == 2
        assert inbox.create.await_count == 2

    async def test_one_failure_raises(self):
        inbox = NotificationInbox.__new__(NotificationInbox)
        inbox.kirak = MagicMock()
        inbox.create = AsyncMock(side_effect=[
            {"statusCode": 200, "status": "success", "data": {"id": 1}},
            KirakException("db down", code="DATABASE_ERROR", status_code=500),
        ])
        with pytest.raises(KirakException) as ei:
            await inbox.create_bulk({"user_ids": [1, 2], "notification_data": {"title": "hi", "message": "hi"}})
        assert ei.value.code == "DATABASE_ERROR"

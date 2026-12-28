# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The PostgreSQL pool skips asyncpg's reset query on release: one round trip per
released connection. asyncpg still rolls back an open transaction first; that part runs
against a live database in test_rate_limit_integration.py."""
from unittest.mock import AsyncMock, patch

import pytest

asyncpg = pytest.importorskip("asyncpg")

from kirak.core.database.drivers.postgres import PostgresDriver, _reset_connection


async def test_the_pool_is_created_with_kiraks_reset():
    with patch.object(asyncpg, "create_pool", AsyncMock()) as create_pool:
        await PostgresDriver({"database": "app"}).connect()
    assert create_pool.call_args.kwargs["reset"] is _reset_connection


async def test_the_reset_sends_nothing():
    conn = AsyncMock()
    await _reset_connection(conn)
    assert conn.mock_calls == []

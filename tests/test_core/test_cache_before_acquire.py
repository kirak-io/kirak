# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A cached read answered from the query cache never takes a pool connection:
the cache is checked before acquire(), so a hit costs no checkout (and, on PostgreSQL,
no release) and does not wait for a free connection."""
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from kirak.core.database.dialects.postgres import PostgresDialect
from kirak.core.operations.count import _count
from kirak.core.operations.exists import _exists
from kirak.core.operations.fetch import _fetch
from kirak.core.operations.search import _search

MODEL = {
    "table": "categories",
    "schema": {"name": {"type": "string", "searchable": True}},
    "access": {op: [{"role": "*"}] for op in ("fetch", "count", "exists", "search")},
}
CACHED = {"statusCode": 200, "data": "from cache"}

OPERATIONS = [
    ("fetch", _fetch, {"where": {"name": "a"}}),
    ("count", _count, {"where": {"name": "a"}}),
    ("exists", _exists, {"where": {"name": "a"}}),
    ("search", _search, {"search": "a"}),
]


def _no_pool():
    def acquire():
        raise AssertionError("a cache hit must not take a pool connection")

    db = SimpleNamespace(dialect=PostgresDialect(), acquire=acquire)
    return SimpleNamespace(models={"categories": MODEL}, db=db, logger=logging.getLogger("test"))


@pytest.mark.parametrize("name, operation, params", OPERATIONS, ids=[o[0] for o in OPERATIONS])
async def test_a_cache_hit_takes_no_connection(name, operation, params):
    module = f"kirak.core.operations.{name}"
    with patch(f"{module}.resolve_cache_config", return_value={"enabled": True, "ttl_seconds": 60}), \
            patch(f"{module}.get_cached", AsyncMock(return_value=CACHED)):
        assert await operation(_no_pool(), "categories", params, {"role": "admin"}) == CACHED

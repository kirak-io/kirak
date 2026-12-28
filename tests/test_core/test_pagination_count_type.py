"""
The pagination count is an int whatever the driver returns for COUNT(*).

Studio's D1 driver decodes result columns by declared model type matched by column name: an app
with a decimal column named "total" (orders.total) gets the pagination count query's alias
"COUNT(*) AS total" back as Decimal. The fetch/search routes serialize with JSONResponse (plain
json.dumps), which cannot serialize Decimal, so every paginated fetch of such an app answered
500 on Workers.

The driver is stubbed at the connection seam (an injected conn): the operation must coerce the
count, for this driver and any other that returns a non-int.
"""
import json
import logging
from decimal import Decimal
from types import SimpleNamespace

import pytest

from kirak.core.database.dialects.sqlite import SQLiteDialect
from kirak.core.operations.fetch import _fetch
from kirak.core.operations.search import _search

pytestmark = pytest.mark.asyncio

MODELS = {
    "items": {
        "table": "items",
        "schema": {
            "name": {"type": "string", "searchable": True},
            "total": {"type": "decimal", "precision": 10, "scale": 2},
        },
        "access": {
            "fetch": [{"role": "admin"}],
            "search": [{"role": "admin"}],
        },
    }
}
ADMIN = {"id": 1, "role": "admin"}


class _Cursor:
    """One count row, then the data rows, whatever the SQL."""

    def __init__(self, count_row, rows):
        self._count_row = count_row
        self._rows = rows

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, query, params=None):
        pass

    async def fetchone(self):
        return self._count_row

    async def fetchall(self):
        return [dict(row) for row in self._rows]


class _Conn:
    def __init__(self, count_row, rows):
        self._cursor = _Cursor(count_row, rows)

    def cursor(self):
        return self._cursor


def _kirak():
    return SimpleNamespace(models=MODELS, logger=logging.getLogger("test"),
                           db=SimpleNamespace(dialect=SQLiteDialect()))


async def test_fetch_pagination_total_from_a_decimal_count_is_an_int():
    conn = _Conn({"total": Decimal("30")}, [{"id": 6, "name": "Product 6", "total": 1.5}])
    result = await _fetch(_kirak(), "items", {"page": 2, "limit": 5}, ADMIN, conn=conn)
    pagination = result["pagination"]
    assert pagination["total"] == 30
    assert type(pagination["total"]) is int
    assert type(pagination["total_pages"]) is int
    json.dumps(result)  # what the fetch route does (JSONResponse); Decimal would raise here


async def test_search_pagination_total_from_a_decimal_count_is_an_int():
    conn = _Conn({"total": Decimal("30")}, [{"id": 6, "name": "Product 6", "total": 1.5}])
    result = await _search(_kirak(), "items", {"search": "Product", "page": 2, "limit": 5}, ADMIN, conn=conn)
    pagination = result["pagination"]
    assert pagination["total"] == 30
    assert type(pagination["total"]) is int
    json.dumps(result)

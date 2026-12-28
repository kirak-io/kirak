# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Bulk create of a model with a unique index checks the existing keys in parts.
SQLite refuses an expression nested deeper than 1,000, which one OR term per record reached."""
import pytest
import pytest_asyncio

from kirak.core.context import set_user_context
from tests.db_engines import sqlite_engine

ROWS = 1500
_ACCESS = [{"role": "*"}]
MODELS = {
    "operations": {
        "table": "operations",
        "schema": {"service": {"type": "string"}, "operation_id": {"type": "string"}},
        "indexes": [{"columns": ["service", "operation_id"], "unique": True}],
        "access": {"fetch": _ACCESS, "create": _ACCESS},
    },
}


@pytest_asyncio.fixture
async def engine(tmp_path):
    crud = await sqlite_engine(tmp_path / "app.db", MODELS)
    set_user_context({"role": "admin", "user_id": 1, "token": None})
    yield crud
    set_user_context(None)
    await crud.db.disconnect()


def _row(number):
    return {"service": "docusign", "operation_id": f"op{number}"}


@pytest.mark.asyncio
async def test_more_rows_than_the_expression_depth(engine):
    result = await engine.create("operations", [_row(i) for i in range(ROWS)])
    assert result["data"]["inserted_count"] == ROWS


@pytest.mark.asyncio
async def test_a_duplicate_is_found_in_every_part(engine):
    taken = [0, ROWS // 2, ROWS - 1]
    await engine.create("operations", [_row(i) for i in taken])
    data = (await engine.create("operations", [_row(i) for i in range(ROWS)]))["data"]
    assert data["inserted_count"] == ROWS - len(taken)
    failed = {f["record"]["operation_id"] for f in data["failed_records"]}
    assert failed == {f"op{i}" for i in taken}

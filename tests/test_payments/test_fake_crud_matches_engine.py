# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""FakeCrud (conftest.py) stands in for the CRUD engine in most payments tests. Each case
here runs on FakeCrud and on a real CrudEngine over SQLite, so the fake cannot drift from
the engine's filter, limit, order and update semantics without a failure."""
import pytest

from kirak.core.context import set_user_context
from kirak.core.database.factory import create_database_driver
from kirak.core.engine import CrudEngine
from kirak.core.exceptions import ValidationError
from tests.test_payments.conftest import DEFAULT_FETCH_LIMIT, FakeCrud, fake_id

MODEL = "notes"
_ADMIN = {"id": 1, "role": "admin"}
_ALL = [{"role": "admin"}]
_MODELS = {
    MODEL: {
        "table": "notes",
        "access": {op: _ALL for op in ("fetch", "create", "update")},
        "schema": {
            "name": {"type": "string"},
            "status": {"type": "string"},
            "refund_key": {"type": "string", "unique": True},
        },
    },
}
_DDL = """
CREATE TABLE notes (
    id          CHAR(36) PRIMARY KEY,
    name        VARCHAR(255),
    status      VARCHAR(32),
    refund_key  VARCHAR(64) UNIQUE,
    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    deleted_at  TIMESTAMP DEFAULT NULL
)
"""
# One more row than the default limit, so the unlimited case shows the cap.
_ROWS = [
    {"name": f"Alpha {n}" if n % 3 == 0 else f"beta {n}",
     "status": ("PAID", "PENDING", "FAILED")[n % 3],
     "refund_key": None if n % 4 == 0 else f"rk_{n}"}
    for n in range(DEFAULT_FETCH_LIMIT + 1)
]
_COMPARED = ("id", "name", "status", "refund_key")


@pytest.fixture
async def stores(tmp_path):
    driver = create_database_driver("sqlite", {"database": str(tmp_path / "fake_crud.db"), "pool_max": 2})
    await driver.connect()
    async with driver.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(_DDL)
            for n in range(len(_ROWS)):
                # Distinct creation times, so "-created_at" has one right order.
                await cur.execute(
                    # The ids FakeCrud gives the same rows.
                    "INSERT INTO notes (id, name, status, refund_key, created_at) VALUES (?, ?, ?, ?, ?)",
                    (fake_id(n + 1), _ROWS[n]["name"], _ROWS[n]["status"], _ROWS[n]["refund_key"], f"2026-01-01 00:00:{n:02d}"),
                )
    fake = FakeCrud()
    for row in _ROWS:
        await fake.create(MODEL, dict(row))
    set_user_context(_ADMIN)
    yield fake, CrudEngine(models=_MODELS, db_pool=driver, auth=None)
    await driver.disconnect()


def _rows(result):
    return [{key: row.get(key) for key in _COMPARED} for row in result["data"]]


@pytest.mark.parametrize("where,options", [
    ({}, {}),
    ({}, {"limit": 3}),
    ({}, {"limit": 100}),
    ({"status": "PAID"}, {"limit": 100}),
    ({"id": fake_id(2)}, {}),
    ({"status__in": ["PAID", "FAILED"]}, {"limit": 100}),
    ({"status__not_in": ["PAID"]}, {"limit": 100}),
    ({"name__ilike": "ALPHA"}, {"limit": 100}),
    ({"refund_key__is_null": True}, {"limit": 100}),
    ({}, {"order_by": "-created_at", "limit": 4}),
    ({"status": "PENDING"}, {"order_by": "-created_at", "limit": 2}),
])
async def test_fetch_matches(stores, where, options):
    fake, engine = stores
    assert _rows(await fake.fetch(MODEL, dict(where), **options)) == _rows(await engine.fetch(MODEL, dict(where), **options))


async def test_a_none_filter_value_is_refused_by_both(stores):
    for store in stores:
        with pytest.raises(ValidationError, match="cannot be null"):
            await store.fetch(MODEL, {"refund_key": None})
        with pytest.raises(ValidationError, match="cannot be null"):
            await store.update(MODEL, {"refund_key": None}, {"status": "PAID"})


async def test_update_count_and_effect_match(stores):
    fake, engine = stores
    where, data = {"status": "FAILED"}, {"status": "REFUNDED"}
    fake_result = await fake.update(MODEL, where, data)
    engine_result = await engine.update(MODEL, where, data)
    assert fake_result["data"]["updated_count"] == engine_result["data"]["updated_count"]
    after = {"status": "REFUNDED"}
    assert _rows(await fake.fetch(MODEL, after, limit=100)) == _rows(await engine.fetch(MODEL, after, limit=100))


async def test_a_duplicate_unique_value_is_refused_by_both(stores):
    fake, engine = stores
    duplicate = {"name": "dup", "status": "PAID", "refund_key": "rk_1"}
    with pytest.raises(Exception):
        await fake.create(MODEL, duplicate)
    with pytest.raises(Exception):
        await engine.create(MODEL, duplicate)

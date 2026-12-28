# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Timezone-aware datetimes through the CRUD engine on a live PostgreSQL.

asyncpg refuses a timezone-aware value for a TIMESTAMP column, which is what Kirak
creates for created_at and every "datetime" field, while Kirak code writes
datetime.now(timezone.utc). Requires KIRAK_INTEGRATION=1 and tests/docker-compose.yml.
"""
import os
from datetime import date, datetime, timedelta, timezone

import pytest

from kirak.core.context import set_user_context
from kirak.core.engine import CrudEngine
from kirak.core.exceptions import ValidationError

pytestmark = pytest.mark.integration

TABLE = "test_timestamp_codec"
MODELS = {"things": {
    "table": TABLE,
    "id_type": "integer",
    "soft_delete": False,
    "access": {op: [{"role": "system"}] for op in ("fetch", "count", "create", "update", "delete", "destroy")},
    "schema": {"name": {"type": "string"}, "happened_on": {"type": "datetime", "required": False},
               "due_on": {"type": "date", "required": False}},
}}
SYSTEM = {"role": "system", "user_id": None, "token": None}
IST = timezone(timedelta(hours=5, minutes=30))


async def _execute(db, sql):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(sql)
            return await cur.fetchall() if sql.lstrip().upper().startswith("SELECT") else None


@pytest.fixture()
async def postgres_db():
    """A pool of its own, on this test's event loop."""
    if not os.getenv("KIRAK_INTEGRATION"):
        pytest.skip("Set KIRAK_INTEGRATION=1 and run docker-compose to enable integration tests")
    from kirak.core.database.factory import create_database_driver

    db = create_database_driver("postgres", {
        "host": os.getenv("TEST_POSTGRES_HOST", "127.0.0.1"),
        "port": int(os.getenv("TEST_POSTGRES_PORT", "5433")),
        "user": os.getenv("TEST_POSTGRES_USER", "kirak"),
        "password": os.getenv("TEST_POSTGRES_PASSWORD", "kirak_test_pw"),
        "database": os.getenv("TEST_POSTGRES_DB", "kirak_test"),
        "pool_min": 1,
        "pool_max": 2,
    })
    await db.connect()
    yield db
    await db.disconnect()


@pytest.fixture()
async def engine(postgres_db):
    # The column types kirak/cli/ddl.py generates, plus a TIMESTAMPTZ an app might add.
    await _execute(postgres_db, f"DROP TABLE IF EXISTS {TABLE}")
    await _execute(postgres_db, f"""CREATE TABLE {TABLE} (
        id SERIAL PRIMARY KEY, name VARCHAR(50) NOT NULL, happened_on TIMESTAMP NULL, due_on DATE NULL,
        zoned TIMESTAMPTZ NULL,
        created_at TIMESTAMP NOT NULL DEFAULT NOW(), updated_at TIMESTAMP NOT NULL DEFAULT NOW())""")
    set_user_context(SYSTEM)
    yield CrudEngine(models=MODELS, db_pool=postgres_db, auth=None)
    await _execute(postgres_db, f"DROP TABLE IF EXISTS {TABLE}")


class TestTimezoneAwareDatetimes:
    async def test_create_and_update_store_utc(self, engine, postgres_db):
        created = await engine.create("things", {
            "name": "a",
            "happened_on": datetime(2026, 9, 1, 17, 30, tzinfo=IST),
        })
        assert created["status"] == "success"
        [row] = await _execute(postgres_db, f"SELECT happened_on FROM {TABLE}")
        assert row["happened_on"] == datetime(2026, 9, 1, 12, 0)

        updated = await engine.update("things", {"name": "a"}, {"happened_on": datetime(2026, 9, 2, 8, 0, tzinfo=timezone.utc)})
        assert updated["status"] == "success"
        [row] = await _execute(postgres_db, f"SELECT happened_on FROM {TABLE}")
        assert row["happened_on"] == datetime(2026, 9, 2, 8, 0)

    async def test_filters_and_destroy_take_aware_values(self, engine):
        await engine.create("things", {"name": "b"})
        now = datetime.now(timezone.utc)

        found = await engine.fetch("things", {"created_at__lt": now + timedelta(days=1)})
        assert [r["name"] for r in found["data"]] == ["b"]
        kept = await engine.destroy("things", {"created_at__lt": now - timedelta(days=1)})
        assert (kept["data"] or {}).get("deleted_count") in (None, 0)
        gone = await engine.destroy("things", {"created_at__lt": now + timedelta(days=1)})
        assert gone["data"]["deleted_count"] == 1

    async def test_timestamptz_columns_are_left_to_asyncpg(self, engine, postgres_db):
        """asyncpg reads a naive value for TIMESTAMPTZ as local time; the codec must
        not touch TIMESTAMPTZ, so an aware value keeps its instant."""
        aware = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
        async with postgres_db.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(f"INSERT INTO {TABLE} (name, zoned) VALUES ($1, $2)", ("c", aware))
                await cur.execute(f"SELECT zoned FROM {TABLE} WHERE name = $1", ("c",))
                [row] = await cur.fetchall()
        assert row["zoned"] == aware


class TestDatesSentAsStrings:
    """Every HTTP client sends dates as ISO-8601 strings, which asyncpg refuses."""

    async def test_writes_parse_datetime_and_date_strings(self, engine, postgres_db):
        created = await engine.create("things", {
            "name": "a",
            "happened_on": "2026-09-01T17:30:00+05:30",
            "due_on": "2026-09-30",
        })
        assert created["status"] == "success"
        [row] = await _execute(postgres_db, f"SELECT happened_on, due_on FROM {TABLE}")
        assert row["happened_on"] == datetime(2026, 9, 1, 12, 0)
        assert row["due_on"] == date(2026, 9, 30)

    async def test_filters_parse_date_strings(self, engine):
        await engine.create("things", {
            "name": "a",
            "happened_on": datetime(2026, 9, 1, 12, 0),
            "due_on": date(2026, 9, 30),
        })
        today = datetime.now(timezone.utc).date().isoformat()

        assert len((await engine.fetch("things", {"created_at__gte": today}))["data"]) == 1
        assert len((await engine.fetch("things", {"happened_on__lt": "2026-09-01T12:00:00Z"}))["data"]) == 0
        assert len((await engine.fetch("things", {"due_on": "2026-09-30"}))["data"]) == 1
        assert len((await engine.fetch("things", {"due_on__in": "2026-09-29,2026-09-30"}))["data"]) == 1
        counted = await engine.count("things", {"happened_on__between": ["2026-09-01", "2026-09-02"]})
        assert counted["data"] == {"count": 1}
        destroyed = await engine.destroy("things", {"created_at__lt": "2000-01-01"})
        assert (destroyed["data"] or {}).get("deleted_count") in (None, 0)

    async def test_graphql_where_parses_date_strings(self, engine):
        await engine.create("things", {"name": "a", "due_on": date(2026, 9, 30)})
        result = await engine.graphql({"query": '{ things(due_on: {gte: "2026-09-01"}, created_at: {gt: "2000-01-01"}) '
                                                 '{ name } }'})
        assert [r["name"] for r in result["data"]["things"]] == ["a"]

    async def test_a_string_that_is_not_a_date_is_a_400(self, engine):
        for call in (engine.fetch("things", {"created_at__gte": "today"}),
                     engine.graphql({"query": '{ things(created_at: {gte: "today"}) { name } }'})):
            with pytest.raises(ValidationError) as caught:
                await call
            assert caught.value.status_code == 400

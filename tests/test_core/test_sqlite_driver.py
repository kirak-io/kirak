# SPDX-License-Identifier: Apache-2.0
"""The SQLite driver on a real database file: values come back with the types MySQL and
PostgreSQL return, transactions and savepoints, the write lock under load, and Kirak's
lock-taking code paths (rate limiter, scheduler) on it. No server needed."""
from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from kirak.cli.ddl import generate_create_table
from kirak.core.builtin_models import load_builtin_models
from kirak.core.database.exceptions import ConnectionError, IntegrityError
from kirak.core.database.factory import create_database_driver
from kirak.core.utils.rate_limit import RateLimiter, RateLimitExceeded

MODEL = {
    "table": "values_probe",
    "id_type": "integer",  # rows are inserted with raw SQL
    "soft_delete": True,
    "schema": {
        "title": {"type": "string"},
        "body": {"type": "text"},
        "qty": {"type": "integer"},
        "ratio": {"type": "float"},
        "price": {"type": "decimal", "precision": 10, "scale": 2},
        "active": {"type": "boolean", "default": True},
        "happened": {"type": "datetime"},
        "due": {"type": "date"},
        "meta": {"type": "json"},
        "slug": {"type": "string", "unique": True},
    },
}


@pytest.fixture
async def db(tmp_path):
    driver = create_database_driver("sqlite", {"database": str(tmp_path / "kirak.db"), "pool_max": 4})
    await driver.connect()
    yield driver
    await driver.disconnect()


async def _sql(db, statement, params=()):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement, params)
            return await cur.fetchall()


async def _create(db, name, config):
    for statement in generate_create_table(name, config, "sqlite").split(";\n"):
        await _sql(db, statement)


async def _insert_probe(db, **values):
    columns = ", ".join(values)
    marks = ", ".join(db.dialect.placeholder(i) for i in range(len(values)))
    rows = await _sql(db, f"INSERT INTO values_probe ({columns}) VALUES ({marks}) RETURNING *", tuple(values.values()))
    return rows[0]


async def test_values_come_back_with_their_types(db):
    await _create(db, "values_probe", MODEL)
    aware = datetime(2026, 3, 1, 12, 30, 15, 250000, tzinfo=timezone(timedelta(hours=2)))
    row = await _insert_probe(
        db, title="2026-01-01 10:00:00", qty=3, ratio=0.5, price=Decimal("12.30"), active=False,
        happened=aware, due=date(2026, 4, 5), meta={"a": [1, 2]},
    )
    assert row["title"] == "2026-01-01 10:00:00"  # a string field is never read as a timestamp
    assert row["qty"] == 3 and row["ratio"] == 0.5
    assert row["price"] == Decimal("12.3") and isinstance(row["price"], Decimal)
    assert row["active"] is False
    assert row["happened"] == datetime(2026, 3, 1, 10, 30, 15, 250000)  # naive UTC, as on MySQL / PostgreSQL
    assert row["due"] == date(2026, 4, 5)
    assert json.loads(row["meta"]) == {"a": [1, 2]}
    assert isinstance(row["created_at"], datetime) and row["deleted_at"] is None


async def test_defaults_and_null(db):
    await _create(db, "values_probe", MODEL)
    row = await _insert_probe(db, title="x")
    assert row["active"] is True
    assert row["price"] is None and row["happened"] is None
    assert abs(row["created_at"] - datetime.now(timezone.utc).replace(tzinfo=None)) < timedelta(minutes=1)


async def test_min_and_max_keep_the_field_type(db):
    await _create(db, "values_probe", MODEL)
    await _insert_probe(db, happened=datetime(2026, 1, 1), due=date(2026, 1, 2))
    await _insert_probe(db, happened=datetime(2026, 2, 1), due=date(2026, 2, 2))
    d = db.dialect
    [row] = await _sql(
        db,
        f"SELECT MAX(happened) AS {d.typed_alias('max_happened', 'datetime')}, "
        f"MIN(due) AS {d.typed_alias('min_due', 'date')}, MAX(title) AS {d.typed_alias('max_title', 'string')} "
        "FROM values_probe",
    )
    assert row == {"max_happened": datetime(2026, 2, 1), "min_due": date(2026, 1, 2), "max_title": None}


# Not ASCII: SQLite's own LOWER and LIKE fold ASCII letters only.
UPPER_UMLAUT = chr(0xC4) + "RGER"
LOWER_UMLAUT_PATTERN = chr(0xE4) + "rg%"


async def test_like_is_case_sensitive_and_ilike_folds_unicode(db):
    await _create(db, "values_probe", MODEL)
    await _insert_probe(db, title="Strasse")
    await _insert_probe(db, title=UPPER_UMLAUT)
    d = db.dialect
    like = d.like_condition('"title"', d.placeholder(0))
    ilike = d.ilike_condition('"title"', d.placeholder(0))
    assert [r["title"] for r in await _sql(db, f"SELECT title FROM values_probe WHERE {like}", ("Str%",))] == ["Strasse"]
    assert await _sql(db, f"SELECT title FROM values_probe WHERE {like}", ("str%",)) == []
    assert await _sql(db, f"SELECT title FROM values_probe WHERE {like}", ("Str_s[e]",)) == []  # [ is literal
    found = await _sql(db, f"SELECT title FROM values_probe WHERE {ilike}", (LOWER_UMLAUT_PATTERN,))
    assert [r["title"] for r in found] == [UPPER_UMLAUT]


async def test_unique_violation_is_an_integrity_error(db):
    await _create(db, "values_probe", MODEL)
    await _insert_probe(db, slug="a")
    with pytest.raises(IntegrityError):
        await _insert_probe(db, slug="a")


async def test_a_failed_transaction_rolls_back_and_a_savepoint_only_its_part(db):
    await _create(db, "values_probe", MODEL)
    async with db.acquire() as conn:
        with pytest.raises(IntegrityError):
            async with conn.transaction():
                await conn.execute("INSERT INTO values_probe (slug) VALUES ('one')")
                await conn.execute("INSERT INTO values_probe (slug) VALUES ('one')")
        async with conn.transaction():
            await conn.execute("INSERT INTO values_probe (slug) VALUES ('kept')")
            with pytest.raises(IntegrityError):
                async with conn.transaction():
                    await conn.execute("INSERT INTO values_probe (slug) VALUES ('inner')")
                    await conn.execute("INSERT INTO values_probe (slug) VALUES ('kept')")
    assert [r["slug"] for r in await _sql(db, "SELECT slug FROM values_probe")] == ["kept"]


async def test_writers_waiting_for_the_lock_do_not_starve_the_holder(tmp_path):
    # With every statement on one small shared thread pool, the writers waiting for the lock
    # took every thread and the transaction holding it could not commit ("database is locked").
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=2))
    db = create_database_driver("sqlite", {"database": str(tmp_path / "kirak.db"), "pool_max": 8})
    await db.connect()
    try:
        await _sql(db, "CREATE TABLE counter (n INTEGER NOT NULL)")
        await _sql(db, "INSERT INTO counter (n) VALUES (0)")

        async def bump():
            async with db.acquire() as conn:
                async with conn.transaction():
                    [row] = await (await conn.execute("SELECT n FROM counter")).fetchall()
                    await asyncio.sleep(0.01)
                    await conn.execute("UPDATE counter SET n = ?1", (row["n"] + 1,))

        await asyncio.wait_for(asyncio.gather(*(bump() for _ in range(8))), timeout=20)
        assert (await _sql(db, "SELECT n FROM counter"))[0]["n"] == 8  # no lost update
    finally:
        await db.disconnect()


async def test_a_connection_returned_mid_transaction_is_rolled_back(db):
    await _create(db, "values_probe", MODEL)

    async def abandoned():
        async with db.acquire() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            await conn.execute("INSERT INTO values_probe (slug) VALUES ('ghost')")
            await asyncio.sleep(10)

    task = asyncio.create_task(abandoned())
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await _sql(db, "SELECT slug FROM values_probe") == []
    await _insert_probe(db, slug="after")  # the write lock was released


@pytest.mark.parametrize("name", ["", ":memory:"])
async def test_a_database_file_is_required(name):
    driver = create_database_driver("sqlite", {"database": name})
    with pytest.raises(ConnectionError, match="path of the SQLite database file"):
        await driver.connect()


async def test_rate_limiter_counts_and_blocks(db):
    await _create(db, "kirak_rate_limits", load_builtin_models([], {})["kirak_rate_limits"])
    limiter = RateLimiter(db, max_requests=3, window_seconds=60)
    results = await asyncio.gather(*(limiter.check("k") for _ in range(3)))
    assert sorted(remaining for remaining, _ in results) == [0, 1, 2]  # no lost update between them
    with pytest.raises(RateLimitExceeded):
        await limiter.check("k")


async def test_scheduler_workers_never_claim_the_same_job(db):
    from kirak.scheduler.backends.database import DatabaseBackend

    models = load_builtin_models(["scheduler"], {})
    for name in ("scheduler_jobs", "scheduler_cron_locks"):
        await _create(db, name, models[name])
    scheduler = SimpleNamespace(db=db, config=SimpleNamespace(job_timeout=60, job_retention_days=7, poll_interval=1))
    backend = DatabaseBackend({}, scheduler)
    await backend.connect()
    ids = {await backend.enqueue("t", {}, run_at=0) for _ in range(5)}

    claimed = await asyncio.gather(*(backend.dequeue("default") for _ in range(7)))
    jobs = [job for job in claimed if job is not None]
    assert sorted(str(job.id) for job in jobs) == sorted(ids)
    await backend.ack(jobs[0].id)
    await backend.nack(jobs[1].id, "boom", retry_at=None)
    assert await backend.reset_stale() == 0  # just started: not stale
    rows = {str(r["id"]): r for r in await _sql(db, "SELECT id, status, completed_at FROM scheduler_jobs")}
    assert rows[str(jobs[0].id)]["status"] == "done" and isinstance(rows[str(jobs[0].id)]["completed_at"], datetime)
    assert rows[str(jobs[1].id)]["status"] == "failed"
    assert await backend.try_acquire_cron_lock("c", slot=60) is True
    assert await backend.try_acquire_cron_lock("c", slot=60) is False

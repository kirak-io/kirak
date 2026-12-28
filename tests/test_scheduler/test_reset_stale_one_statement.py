"""reset_stale: one statement recovers expired leases; out-of-attempts jobs fail, the rest go back to pending."""
import pathlib
import tempfile
import uuid
from types import SimpleNamespace

import pytest

from kirak.cli.ddl import generate_create_table
from kirak.core.builtin_models import load_builtin_models
from kirak.scheduler.backends.database import DatabaseBackend
from tests import no_transaction_db


@pytest.fixture
async def backend():
    tmp = pathlib.Path(tempfile.mkdtemp())
    db = no_transaction_db.driver(tmp / "db.sqlite")
    await db.connect()
    models = load_builtin_models(["scheduler"], {})
    async with db.acquire() as conn:
        for name in ("scheduler_jobs", "scheduler_cron_locks"):
            for statement in generate_create_table(name, models[name], "sqlite").split(";\n"):
                await conn.execute(statement)
    scheduler = SimpleNamespace(db=db, config=SimpleNamespace(job_timeout=0.1, job_retention_days=7, poll_interval=1))
    backend = DatabaseBackend({}, scheduler)
    await backend.connect()
    yield backend, db
    await db.disconnect()


async def _insert_expired(db, task, attempts, max_attempts):
    async with db.acquire() as conn:
        await conn.execute(
            "INSERT INTO scheduler_jobs (id, queue, task, payload, run_at, status, priority, attempts, max_attempts, "
            "lease_until) VALUES (?, 'default', ?, '{}', 0, 'running', 0, ?, ?, 1)",
            (str(uuid.uuid4()), task, attempts, max_attempts),
        )


async def _status(db, task):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT status, error FROM scheduler_jobs WHERE task = ?", (task,))
            row = await cur.fetchone()
            return (row["status"], row["error"])


async def test_reset_is_one_statement_and_splits_the_outcomes(backend, monkeypatch):
    import kirak.core.database.drivers.sqlite as drivers

    backend, db = backend
    await _insert_expired(db, "retry_me", attempts=0, max_attempts=3)
    await _insert_expired(db, "give_up", attempts=3, max_attempts=3)
    statements = []
    for name in dir(drivers):
        cls = getattr(drivers, name)
        if isinstance(cls, type) and hasattr(cls, "execute"):
            real = cls.execute

            async def counted(self, query, params=None, _real=real):
                if "scheduler_jobs" in query:
                    statements.append(query)
                return await _real(self, query, params)

            monkeypatch.setattr(cls, "execute", counted)

    assert await backend.reset_stale("default") == 2
    assert len(statements) == 1
    assert (await _status(db, "retry_me"))[0] == "pending"
    status, error = await _status(db, "give_up")
    assert status == "failed" and error

"""try_acquire_cron_lock: one statement per claim on SQLite and Postgres, one winner per slot."""
import asyncio
from types import SimpleNamespace

import pytest

from kirak.cli.ddl import generate_create_table
from kirak.core.builtin_models import load_builtin_models
from kirak.scheduler.backends.database import DatabaseBackend
from tests import no_transaction_db

SLOT = 1_800_000_000


@pytest.fixture
async def backend(tmp_path):
    db = no_transaction_db.driver(tmp_path / "db.sqlite")
    await db.connect()
    models = load_builtin_models(["scheduler"], {})
    async with db.acquire() as conn:
        for name in ("scheduler_jobs", "scheduler_cron_locks"):
            for statement in generate_create_table(name, models[name], "sqlite").split(";\n"):
                await conn.execute(statement)
    scheduler = SimpleNamespace(db=db, config=SimpleNamespace(job_timeout=0.1, job_retention_days=7, poll_interval=1))
    backend = DatabaseBackend({}, scheduler)
    await backend.connect()
    yield backend
    await db.disconnect()


async def test_a_claim_is_one_statement_when_the_cron_already_fired(backend, monkeypatch):
    import kirak.core.database.drivers.sqlite as drivers

    assert await backend.try_acquire_cron_lock("tick_a", slot=SLOT) is True
    statements = []
    for name in dir(drivers):
        cls = getattr(drivers, name)
        if isinstance(cls, type) and hasattr(cls, "execute"):
            real = cls.execute

            async def counted(self, query, params=None, _real=real):
                statements.append(query)
                return await _real(self, query, params)

            monkeypatch.setattr(cls, "execute", counted)
    assert await backend.try_acquire_cron_lock("tick_a", slot=SLOT) is False
    assert len(statements) == 1


async def test_two_claims_for_one_slot_have_one_winner(backend):
    results = await asyncio.gather(*(backend.try_acquire_cron_lock("tick_a", slot=SLOT) for _ in range(5)))
    assert results.count(True) == 1


async def test_the_next_slot_is_claimed_again(backend):
    assert await backend.try_acquire_cron_lock("tick_a", slot=SLOT) is True
    assert await backend.try_acquire_cron_lock("tick_a", slot=SLOT + 60) is True
    assert await backend.try_acquire_cron_lock("tick_a", slot=SLOT + 60) is False

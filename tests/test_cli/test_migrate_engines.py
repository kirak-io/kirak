# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A migration file and its kirak_migrations row apply together on each engine.

PostgreSQL and SQLite roll back a file that fails halfway (DDL is transactional); MySQL commits
each DDL statement itself, so the statements before the failure stay, and the row is not written.
Run with KIRAK_INTEGRATION=1 and tests/docker-compose.yml up.
"""
import os

import pytest
import pytest_asyncio

from kirak.cli.ddl import dialect_of
from kirak.cli.runner import _applied_info, _apply_file, _bootstrap, get_status
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

TABLE = "dt140_tags"
VERSION = "29990101000000"


def _file(dialect: str, *statements: str) -> str:
    tag = dialect.upper()
    return f"-- BEGIN:{tag}\n" + "".join(f"{s};\n" for s in statements) + f"-- END:{tag}\n"


@pytest_asyncio.fixture(params=ENGINES)
async def db(request, tmp_path_factory):
    from kirak.core.database.factory import create_database_driver

    driver = create_database_driver(request.param, connect_config(request.param, tmp_path_factory))
    await driver.connect()
    dialect = dialect_of(request.param)
    await _bootstrap(driver, dialect)
    await _sql(driver, f"DROP TABLE IF EXISTS {TABLE}")
    await _sql(driver, f"DELETE FROM kirak_migrations WHERE version = '{VERSION}'")
    yield driver, dialect, request.param
    await _sql(driver, f"DROP TABLE IF EXISTS {TABLE}")
    await _sql(driver, f"DELETE FROM kirak_migrations WHERE version = '{VERSION}'")
    await driver.disconnect()


async def _sql(driver, statement):
    async with driver.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement)


async def _has_table(driver, engine) -> bool:
    query = {
        "sqlite": f"SELECT name FROM sqlite_master WHERE type = 'table' AND name = '{TABLE}'",
        "postgres": f"SELECT table_name FROM information_schema.tables WHERE table_name = '{TABLE}'",
        "mysql": f"SELECT table_name FROM information_schema.tables WHERE table_schema = DATABASE() AND table_name = '{TABLE}'",
    }[engine]
    async with driver.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(query)
            return bool(await cur.fetchall())


async def test_a_file_that_fails_halfway(db):
    driver, dialect, engine = db
    content = _file(dialect, f"CREATE TABLE {TABLE} (id INTEGER PRIMARY KEY)", "ALTER TABLE dt140_missing ADD COLUMN x INTEGER")

    with pytest.raises(Exception):
        await _apply_file(driver, content, dialect, VERSION, "halfway")

    assert VERSION not in await _applied_info(driver)
    # Transactional DDL rolls the CREATE back; MySQL committed it before the failure
    assert await _has_table(driver, engine) is (engine == "mysql")


async def test_a_file_that_succeeds_is_applied_and_recorded(db):
    driver, dialect, engine = db
    await _apply_file(driver, _file(dialect, f"CREATE TABLE {TABLE} (id INTEGER PRIMARY KEY)"), dialect, VERSION, "ok")
    assert VERSION in await _applied_info(driver)
    assert await _has_table(driver, engine)


async def test_an_applied_migration_without_its_file_is_in_the_status(db, tmp_path, monkeypatch, tmp_path_factory):
    driver, dialect, engine = db
    await _apply_file(driver, _file(dialect, f"CREATE TABLE {TABLE} (id INTEGER PRIMARY KEY)"), dialect, VERSION,
                      f"{VERSION}_tags")
    config = {**connect_config(engine, tmp_path_factory), "type": engine}
    monkeypatch.setattr("kirak.cli.runner.get_database_config", lambda: config)
    # The fixture's driver, so SQLite reads the same file; the fixture disconnects it
    monkeypatch.setattr("kirak.cli.runner.create_database_driver", lambda *_args: _Connected(driver))

    row, = [row for row in await get_status(tmp_path) if row["version"] == VERSION]

    assert (row["name"], row["status"]) == (f"{VERSION}_tags", "applied (FILE MISSING)") and row["applied_at"]


class _Connected:
    """A driver that is already connected and stays so."""

    def __init__(self, driver):
        self.acquire = driver.acquire

    async def connect(self):
        pass

    async def disconnect(self):
        pass

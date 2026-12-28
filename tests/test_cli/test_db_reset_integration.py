# SPDX-License-Identifier: Apache-2.0
"""`kirak db reset --force` against a real database. On MySQL 8, information_schema
returns the column as TABLE_NAME, so reading row["table_name"] failed and reset dropped nothing.

Requires ``KIRAK_INTEGRATION=1`` and live MySQL + Postgres (``tests/docker-compose.yml``); SQLite is a temporary file.
"""
from __future__ import annotations

import json
import os

import pytest

from kirak.cli.ddl import dialect_of
from kirak.cli.runner import drop_all_tables
from kirak.core.database.factory import create_database_driver, get_database_config
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

_COUNT_TABLES = {
    "mysql": "SELECT COUNT(*) AS n FROM information_schema.tables WHERE table_schema = DATABASE()",
    "postgres": "SELECT COUNT(*) AS n FROM pg_tables WHERE schemaname = 'public'",
    "sqlite": "SELECT COUNT(*) AS n FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'",
}


@pytest.fixture(params=ENGINES)
def project(request, tmp_path, tmp_path_factory, monkeypatch):
    config = connect_config(request.param, tmp_path_factory)
    database = {"type": request.param, "name": config["database"]}
    if request.param != "sqlite":
        database.update(host=config["host"], port=config["port"], user=config["user"])
        monkeypatch.setenv("DB_PASSWORD", config["password"])
    (tmp_path / "kirak.json").write_text(json.dumps({"database": database}), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    return request.param


async def _count_tables(engine, create_probe=False):
    driver = create_database_driver(engine, get_database_config())
    await driver.connect()
    try:
        async with driver.acquire() as conn:
            async with conn.cursor() as cur:
                if create_probe:
                    await cur.execute("CREATE TABLE IF NOT EXISTS lt_reset_probe (id INT)")
                await cur.execute(_COUNT_TABLES[engine])
                return (await cur.fetchone())["n"]
    finally:
        await driver.disconnect()


async def test_reset_drops_every_table(project):
    assert await _count_tables(project, create_probe=True) >= 1
    await drop_all_tables(dialect_of(project))
    assert await _count_tables(project) == 0

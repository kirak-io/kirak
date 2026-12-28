# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
The databases the integration tests run on, and how to connect to each.

MySQL and PostgreSQL come from tests/docker-compose.yml (TEST_MYSQL_* / TEST_POSTGRES_*
override the defaults); SQLite is a new database file in a pytest temporary directory.
"""
from __future__ import annotations

import importlib.util
import os
from typing import Any, Dict

import pytest

ENGINES = ("mysql", "postgres", "sqlite")

_SERVERS = {
    "mysql": ("asyncmy", "TEST_MYSQL", "3307"),
    "postgres": ("asyncpg", "TEST_POSTGRES", "5433"),
}


def connect_config(engine: str, tmp_path_factory: pytest.TempPathFactory, pool_max: int = 2) -> Dict[str, Any]:
    """The create_database_driver config for a test database of `engine`; skips the test
    when the engine's driver package is not installed."""
    if engine == "sqlite":
        path = tmp_path_factory.mktemp("sqlite") / "kirak_test.db"
        return {"database": str(path), "pool_min": 1, "pool_max": pool_max}
    driver, prefix, port = _SERVERS[engine]
    if importlib.util.find_spec(driver) is None:
        pytest.skip(f"{driver} not installed -- cannot run the {engine} variant")
    return {
        "host": os.getenv(f"{prefix}_HOST", "127.0.0.1"),
        "port": int(os.getenv(f"{prefix}_PORT", port)),
        "user": os.getenv(f"{prefix}_USER", "kirak"),
        "password": os.getenv(f"{prefix}_PASSWORD", "kirak_test_pw"),
        "database": os.getenv(f"{prefix}_DB", "kirak_test"),
        "pool_min": 1,
        "pool_max": pool_max,
    }


def placeholders(engine: str, count: int) -> str:
    """`count` comma-separated parameter placeholders in the engine's style."""
    if engine == "mysql":
        return ", ".join(["%s"] * count)
    mark = "$" if engine == "postgres" else "?"
    return ", ".join(f"{mark}{i + 1}" for i in range(count))


async def sqlite_engine(path, models: Dict[str, Any]):
    """A connected CrudEngine on a new SQLite database file at `path`, with a table for each
    model (from kirak db's DDL). The caller disconnects engine.db."""
    from kirak.cli.ddl import generate_create_table
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine

    db = create_database_driver("sqlite", {"database": str(path), "pool_min": 1, "pool_max": 4})
    await db.connect()
    async with db.acquire() as conn:
        for name, config in models.items():
            for statement in generate_create_table(name, config, "sqlite").split(";\n"):
                await conn.execute(statement)
    return CrudEngine(models=models, db_pool=db, auth=None)

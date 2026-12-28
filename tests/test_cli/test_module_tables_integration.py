# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Every module's tables and indexes on live MySQL and PostgreSQL: created by `kirak db migrate`
on a new project and by `kirak db makemigrations` + `migrate` when a module is enabled later.

Requires KIRAK_INTEGRATION=1 and tests/docker-compose.yml; skipped otherwise.
"""
from __future__ import annotations

import asyncio
import json
import os

import pytest

from kirak.core.builtin_models import load_builtin_models
from kirak.core.database.factory import create_database_driver
from tests.db_engines import connect_config
from tests.test_cli.test_module_tables import (ALL_MODULES, MODULES_WITH_TABLES, NOTES, _expected, _kirak,
                                               _manifest, project)  # noqa: F401  (fixture)

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

ENGINES = ("mysql", "postgres")
# Only the tables these tests create are dropped: other integration tests share the database.
OWN_TABLES = sorted(_expected({"notes": NOTES, **load_builtin_models(ALL_MODULES, {"notes": NOTES})})[0]
                    | {"kirak_migrations"})


async def _sql(config, engine, queries):
    db = create_database_driver(engine, config)
    await db.connect()
    try:
        async with db.acquire() as conn:
            async with conn.cursor() as cur:
                for query in queries:
                    await cur.execute(query)
                return await cur.fetchall() if queries[-1].lstrip().upper().startswith("SELECT") else None
    finally:
        await db.disconnect()


def _run(config, engine, *queries):
    return asyncio.run(_sql(config, engine, queries))


def _drop_own_tables(config, engine):
    quote = (lambda t: f"`{t}`") if engine == "mysql" else (lambda t: f'"{t}"')
    _run(config, engine, *(f"DROP TABLE IF EXISTS {quote(table)}" for table in OWN_TABLES))


def _schema(config, engine):
    if engine == "mysql":
        tables = _run(config, engine, "SELECT table_name AS name FROM information_schema.tables"
                                      " WHERE table_schema = DATABASE()")
        indexes = _run(config, engine, "SELECT DISTINCT index_name AS name FROM information_schema.statistics"
                                       " WHERE table_schema = DATABASE()")
    else:
        tables = _run(config, engine, "SELECT tablename AS name FROM pg_tables WHERE schemaname = 'public'")
        indexes = _run(config, engine, "SELECT indexname AS name FROM pg_indexes WHERE schemaname = 'public'")
    return {r["name"] for r in tables}, {r["name"] for r in indexes}


def _assert_created(config, engine, models):
    tables, indexes = _schema(config, engine)
    want_tables, want_indexes = _expected(models)
    assert want_tables - tables == set()
    assert want_indexes - indexes == set()


@pytest.fixture(params=ENGINES)
def server(request, project, tmp_path_factory, monkeypatch):  # noqa: F811
    engine = request.param
    config = connect_config(engine, tmp_path_factory)
    monkeypatch.setenv("DB_PASSWORD", config["password"])
    database = {"type": engine, "host": config["host"], "port": config["port"], "user": config["user"],
                "name": config["database"]}

    def manifest(modules):
        _manifest(project, modules)
        data = json.loads((project / "kirak.json").read_text(encoding="utf-8"))
        data["database"] = database
        (project / "kirak.json").write_text(json.dumps(data), encoding="utf-8")

    _drop_own_tables(config, engine)
    try:
        yield engine, config, manifest
    finally:
        _drop_own_tables(config, engine)


def test_a_new_project_gets_every_modules_tables(server):
    engine, config, manifest = server
    manifest(ALL_MODULES)
    _kirak("db", "makemigrations")
    _kirak("db", "migrate")
    _assert_created(config, engine, {"notes": NOTES, **load_builtin_models(ALL_MODULES, {"notes": NOTES})})


@pytest.mark.parametrize("module", MODULES_WITH_TABLES)
def test_enabling_a_module_later_creates_its_tables(server, module):
    engine, config, manifest = server
    manifest([])
    _kirak("db", "makemigrations")
    _kirak("db", "migrate")
    manifest([module])
    _kirak("db", "makemigrations", f"enable_{module}")
    _kirak("db", "migrate")
    _assert_created(config, engine, load_builtin_models([module], {}))


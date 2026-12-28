# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Every module's tables and indexes, from its models file, on SQLite: created by `kirak db migrate`
on a new project, by `kirak db makemigrations` + `migrate` when the module is enabled later (in
kirak.json or kirak.local.json), and by the same SQL applied in one batch on a database without transactions."""
from __future__ import annotations

import base64
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from kirak.catalog import specs
from kirak.cli import _app
from kirak.cli.migration_diff import _strict_statements
from kirak.cli.ddl import generate_migration_sql
from kirak.cli.sql_split import split_statements
from kirak.core.builtin_models import load_builtin_models
from kirak.core.utils.ids import with_id_types
from tests import no_transaction_db

ALL_MODULES = [m.name for m in specs.MODULES if not m.always_enabled]
MODULES_WITH_TABLES = [m.name for m in specs.MODULES if m.models_file and not m.always_enabled]
NOTES = {"table": "notes", "schema": {"title": {"type": "string"}}, "access": {"fetch": [{"role": "user"}]}}


def _expected(models):
    """The tables and the index names kirak db gives them."""
    tables, indexes = set(), set()
    for name, config in models.items():
        table = config.get("table") or name
        tables.add(table)
        for entry in config.get("indexes") or []:
            prefix = "uq" if entry.get("unique") else "idx"
            indexes.add(f"{prefix}_{table}_{'_'.join(entry['columns'])}")
    return tables, indexes


def _schema(path):
    db = sqlite3.connect(path)
    try:
        rows = db.execute("SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
    finally:
        db.close()
    return {name for kind, name in rows if kind == "table"}, {name for kind, name in rows if kind == "index"}


def _assert_created(path, models):
    tables, indexes = _schema(path)
    want_tables, want_indexes = _expected(models)
    assert want_tables - tables == set()
    assert want_indexes - indexes == set()



@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DB_PASSWORD", raising=False)
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "notes.json").write_text(json.dumps(NOTES), encoding="utf-8")
    return tmp_path


def _manifest(root, modules, name="kirak.json"):
    data = {"modules": modules}
    if name == "kirak.json":
        data.update(version="1.0.0", title="module tables", database={"type": "sqlite", "name": "app.db"})
    (root / name).write_text(json.dumps(data), encoding="utf-8")


def _kirak(*args):
    result = CliRunner().invoke(_app, list(args))
    assert result.exit_code == 0, result.output
    return result.output


def test_a_new_project_gets_every_modules_tables(project):
    _manifest(project, ALL_MODULES)
    _kirak("db", "makemigrations")
    _kirak("db", "migrate")
    _assert_created(project / "app.db", {"notes": NOTES, **load_builtin_models(ALL_MODULES, {})})


@pytest.mark.parametrize("module", MODULES_WITH_TABLES)
def test_enabling_a_module_later_creates_its_tables(project, module):
    _manifest(project, [])
    _kirak("db", "makemigrations")
    _kirak("db", "migrate")
    tables, _ = _schema(project / "app.db")
    module_tables = _expected(load_builtin_models([module], {}))[0] - _expected(load_builtin_models([], {}))[0]
    assert not module_tables & tables

    _manifest(project, [module])
    _kirak("db", "makemigrations", f"enable_{module}")
    _kirak("db", "migrate")
    _assert_created(project / "app.db", load_builtin_models([module], {}))


def test_a_module_enabled_in_kirak_local_json_gets_its_tables(project):
    _manifest(project, [])
    _kirak("db", "makemigrations")
    _kirak("db", "migrate")
    _manifest(project, ["ai"], name="kirak.local.json")
    _kirak("db", "makemigrations", "enable_ai")
    _kirak("db", "migrate")
    _assert_created(project / "app.db", load_builtin_models(["ai"], {}))


@pytest.fixture
async def d1(tmp_path):
    driver = no_transaction_db.driver(tmp_path / "d1.sqlite")
    await driver.connect()
    yield driver, tmp_path / "d1.sqlite"
    await driver.disconnect()


@pytest.mark.parametrize("module", MODULES_WITH_TABLES)
async def test_a_migration_without_transactions_creates_a_module_enabled_later(d1, module):
    driver, path = d1
    before = with_id_types({"notes": NOTES, **load_builtin_models([], {"notes": NOTES})})
    after = with_id_types({"notes": NOTES, **load_builtin_models([module], {"notes": NOTES})})
    created = split_statements(generate_migration_sql(before)["sqlite"], "sqlite")
    assert await no_transaction_db.apply_batch(driver, "v1", "initial", created)
    changed = [statement for block in _strict_statements(before, before, after, "sqlite", [])
               for statement in split_statements(block, "sqlite")]
    assert await no_transaction_db.apply_batch(driver, "v2", f"enable_{module}", changed)
    _assert_created(path, after)



@pytest.fixture
def app_env(monkeypatch):
    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "test-only-" + "0" * 54)
    monkeypatch.setenv("KIRAK_AUTH_ENCRYPTION_KEYS", base64.b64encode(b"k" * 32).decode())
    monkeypatch.delenv("KIRAK_AUTH_VERIFICATION_KEY", raising=False)
    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)


def test_an_app_with_modules_enabled_starts(project, app_env):
    """Startup runs a step for every enabled module; a step that is gone must not still be called."""
    from kirak.kirak_instance import create_kirak_app

    _manifest(project, ["notifications"])
    _kirak("db", "makemigrations")
    _kirak("db", "migrate")
    with TestClient(create_kirak_app(models_path=str(project / "models"))):
        pass

# SPDX-License-Identifier: Apache-2.0
"""A Kirak upgrade that changes one of Kirak's own tables reaches the database only through a migration
file: `kirak db makemigrations` writes the change, with Kirak's data step for it, and the file applies
as a deploy target without transactions applies it (one batch)."""
import json
import os
import sqlite3

import pytest

from kirak.cli import migration_diff
from kirak.cli.runner import migration_version
from kirak.cli.sql_split import _extract_block, split_statements
from tests import no_transaction_db
from tests.test_cli.leak_harness import run_cli

TABLE = "auth_mfa"
STEP = "0001_move_note"
# The data step Kirak ships with the change: the old column's values move to the new one before the drop.
STEP_SQL = "".join(f"-- BEGIN:{dialect}\nUPDATE auth_mfa SET note = legacy_note;\n-- END:{dialect}\n"
                   for dialect in ("MYSQL", "POSTGRESQL", "SQLITE"))


_INSTALLED_RELEASE = migration_diff.load_builtin_models


@pytest.fixture(autouse=True)
def restore_environ():
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    (root / "models").mkdir(parents=True)
    (root / "kirak.json").write_text(json.dumps({"database": {"type": "sqlite", "name": "app.db"}}),
                                     encoding="utf-8")
    (root / ".env").write_text("KIRAK_AUTH_JWT_SECRET_KEY=x\n", encoding="utf-8")
    (root / "models" / "posts.json").write_text(json.dumps({"table": "posts", "schema": {"title": {"type": "string"}}}),
                                                encoding="utf-8")
    monkeypatch.chdir(root)
    monkeypatch.setattr(migration_diff, "_BUILTIN_MIGRATIONS_DIR", tmp_path / "builtin")
    return root


def _kirak_release(monkeypatch, **fields):
    """Kirak's own tables as a release that gives auth_mfa these extra fields defines them."""
    def released(modules, app_models):
        models = _INSTALLED_RELEASE(modules, app_models)
        table = models[TABLE]
        models[TABLE] = {**table, "schema": {**table["schema"], **fields}}
        return models

    monkeypatch.setattr(migration_diff, "load_builtin_models", released)


def _files(root):
    return sorted((root / "migrations").glob("[0-9]*.sql"))


async def _apply_in_batches(driver, root):
    for path in _files(root):
        statements = split_statements(_extract_block(path.read_text(encoding="utf-8"), "sqlite"), "sqlite")
        await no_transaction_db.apply_batch(driver, migration_version(path), path.stem, statements)


def test_an_upgrade_that_changes_a_kirak_table_produces_a_migration(project, monkeypatch):
    assert run_cli(["db", "makemigrations"]).exit_code == 0
    _kirak_release(monkeypatch, note={"type": "string"})

    check = run_cli(["db", "makemigrations", "--check", "--json"])
    assert check.exit_code == 1 and check.envelope["problems"][0]["code"] == "models_not_migrated"
    assert run_cli(["db", "makemigrations", "upgrade"]).exit_code == 0

    [_, upgrade] = _files(project)
    sql = _extract_block(upgrade.read_text(encoding="utf-8"), "sqlite")
    assert sql == 'ALTER TABLE "auth_mfa" ADD COLUMN "note" VARCHAR(255);'
    assert run_cli(["db", "makemigrations", "--check"]).exit_code == 0
    assert run_cli(["db", "migrate"]).stdout.strip() == "2 applied, 0 already applied."
    with sqlite3.connect(project / "app.db") as conn:
        assert "note" in [row[1] for row in conn.execute("PRAGMA table_info(auth_mfa)")]


async def test_a_data_step_moves_the_rows_before_the_drop_in_a_batch_without_transactions(project, monkeypatch,
                                                                                         tmp_path):
    _kirak_release(monkeypatch, legacy_note={"type": "string"})
    assert run_cli(["db", "makemigrations"]).exit_code == 0
    driver = no_transaction_db.driver(project / "d1.sqlite")
    await driver.connect()
    try:
        await _apply_in_batches(driver, project)
        async with driver.acquire() as conn:
            await conn.execute("INSERT INTO auth_mfa (id, user_id, legacy_note) VALUES ('a', 'u', 'kept')", None)

        _kirak_release(monkeypatch, note={"type": "string"})
        (tmp_path / "builtin" / TABLE).mkdir(parents=True)
        (tmp_path / "builtin" / TABLE / f"{STEP}.sql").write_text(STEP_SQL, encoding="utf-8")
        assert run_cli(["db", "makemigrations", "move_note"]).exit_code == 1  # the drop needs confirming
        assert run_cli(["db", "makemigrations", "move_note", "--allow-data-loss"]).exit_code == 0
        content = _files(project)[-1].read_text(encoding="utf-8")
        assert f"-- + DATA STEP: {TABLE}/{STEP}" in content and "-- + DROP: auth_mfa.legacy_note" in content

        await _apply_in_batches(driver, project)
        async with driver.acquire() as conn:
            rows = await (await conn.execute("SELECT note FROM auth_mfa", None)).fetchall()
            columns = await (await conn.execute("SELECT name FROM pragma_table_info('auth_mfa')", None)).fetchall()
    finally:
        await driver.disconnect()

    assert [row["note"] for row in rows] == ["kept"]
    assert "legacy_note" not in [column["name"] for column in columns]

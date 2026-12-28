# SPDX-License-Identifier: Apache-2.0
"""`kirak db` reads project files saved with a UTF-8 BOM, as the runtime and
`kirak validate` do (Windows PowerShell 5.1 `Set-Content -Encoding utf8` writes one)."""
import json
import os

import pytest

from kirak.cli import output
from tests.test_cli.leak_harness import run_cli

BOM = "\ufeff"
DATABASE = {"type": "mysql", "host": "127.0.0.1", "port": 1, "name": "test", "user": "app"}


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

    def write(name, data):
        (root / name).write_text(BOM + json.dumps(data), encoding="utf-8")

    write("models/posts.json", {"table": "posts", "schema": {"title": {"type": "string"}}})
    write("kirak.json", {"database": DATABASE})
    write("kirak.local.json", {"database": {"name": "local"}})
    (root / ".env").write_text("DB_PASSWORD=x\nKIRAK_AUTH_JWT_SECRET_KEY=x\n", encoding="utf-8")
    monkeypatch.chdir(root)
    return root, write


def test_makemigrations_reads_a_snapshot_with_a_bom(project):
    root, write = project
    (root / "migrations").mkdir()
    write("migrations/models_snapshot.json", {})
    result = run_cli(["db", "makemigrations", "--dry-run", "--json"])
    assert result.exit_code == output.EXIT_OK, result.stdout
    assert any("`posts`" in s for s in result.envelope["data"]["mysql"])


def test_the_first_migration_reads_files_with_a_bom(project):
    root, _ = project
    result = run_cli(["db", "makemigrations"])
    assert result.exit_code == 0, result.stderr
    assert "posts" in next((root / "migrations").glob("[0-9]*_initial.sql")).read_text(encoding="utf-8")

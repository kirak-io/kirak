# SPDX-License-Identifier: Apache-2.0
"""kirak deploy stops before the upload when a model change has no migration."""
import json
from unittest.mock import AsyncMock, patch

from kirak.cli.deploy import engine
from tests.test_cli.leak_harness import run_cli


def _project_with_posts(tmp_path, monkeypatch, fields):
    monkeypatch.setenv("KIRAK_SKIP_VERSION_CHECK", "1")
    root = tmp_path / "blog"
    (root / "models").mkdir(parents=True)
    (root / "kirak.json").write_text('{"database": {"type": "sqlite", "name": "app.db"}}', encoding="utf-8")
    _write_posts(root, fields)
    return root


def _write_posts(root, fields):
    (root / "models" / "posts.json").write_text(json.dumps(
        {"table": "posts", "schema": fields, "indexes": [{"columns": ["title"]}]}), encoding="utf-8")


def _make_migration(root, monkeypatch, *flags):
    monkeypatch.chdir(root)
    result = run_cli(["db", "makemigrations", *flags])
    assert result.exit_code == 0, result.output


TITLE = {"title": {"type": "string", "max_length": 100}}


async def test_a_model_change_without_a_migration_stops_the_deploy(tmp_path, monkeypatch):
    root = _project_with_posts(tmp_path, monkeypatch, TITLE)
    _make_migration(root, monkeypatch)
    assert not engine.has_blocking_errors(await engine.run_preflight(root, None))

    _write_posts(root, {**TITLE, "views": {"type": "integer"}})
    blocking = [p for p in await engine.run_preflight(root, None) if p.severity == "error"]
    assert [p.code for p in blocking] == ["models_not_migrated"]
    assert blocking[0].hint == "Run `kirak db makemigrations`."


async def test_a_project_without_its_first_migration_is_not_deployed(tmp_path, monkeypatch):
    root = _project_with_posts(tmp_path, monkeypatch, TITLE)
    blocking = [p.code for p in await engine.run_preflight(root, None) if p.severity == "error"]
    assert blocking == ["models_not_migrated"]


async def test_each_change_a_migration_cannot_make_is_named(tmp_path, monkeypatch):
    root = _project_with_posts(tmp_path, monkeypatch, TITLE)
    _make_migration(root, monkeypatch)
    _write_posts(root, {"title": {"type": "string", "max_length": 50}})
    blocking = [p for p in await engine.run_preflight(root, None) if p.severity == "error"]
    assert [p.code for p in blocking] == ["models_not_migrated", "unsafe_change"]
    assert "title" in blocking[1].message


async def test_migrations_are_not_checked_in_a_project_that_does_not_validate(tmp_path, monkeypatch):
    root = _project_with_posts(tmp_path, monkeypatch, {"title": {"type": "no_such_type"}})
    codes = [p.code for p in await engine.run_preflight(root, None)]
    assert "VALIDATION_FAILED" in codes and "models_not_migrated" not in codes


async def test_an_unmigrated_project_is_not_uploaded(tmp_path, monkeypatch):
    root = _project_with_posts(tmp_path, monkeypatch, TITLE)
    with patch("kirak.cli.deploy.client.upload_deploy", AsyncMock()) as upload:
        data, problems = await engine.execute_deploy(root)
    assert data is None and "models_not_migrated" in [p.code for p in problems]
    upload.assert_not_called()

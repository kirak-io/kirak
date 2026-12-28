# SPDX-License-Identifier: Apache-2.0
"""`kirak db makemigrations --dry-run [--json]`: shows the SQL, writes nothing."""

import json
import os

import pytest

from kirak.cli import output
from kirak.core.utils.ids import with_id_types
from tests.test_cli.leak_harness import assert_no_leak, run_cli, secret_project

SNAPSHOT = "models_snapshot.json"


@pytest.fixture(autouse=True)
def restore_environ():
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = secret_project(tmp_path / "proj")
    monkeypatch.chdir(root)
    return root


def _with_snapshot(root, models=None):
    (root / "migrations").mkdir(exist_ok=True)
    (root / "migrations" / SNAPSHOT).write_text(json.dumps(with_id_types(models or {})), encoding="utf-8")


def _files(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


class TestDryRun:
    def test_json_shows_the_sql_and_writes_nothing(self, project):
        _with_snapshot(project)
        before = _files(project)
        snapshot = (project / "migrations" / SNAPSHOT).read_text(encoding="utf-8")
        result = run_cli(["db", "makemigrations", "--dry-run", "--json"])
        assert result.exit_code == output.EXIT_OK
        env = result.envelope
        assert (env["command"], env["ok"], env["problems"]) == ("db makemigrations", True, [])
        assert set(env["data"]) == {"changes", "mysql", "postgresql", "sqlite", "notes", "drops"}
        assert env["data"]["changes"] is True
        assert any("CREATE TABLE IF NOT EXISTS `posts`" in s for s in env["data"]["mysql"])
        assert any('"posts"' in s for s in env["data"]["postgresql"])
        assert any('"id" INTEGER PRIMARY KEY AUTOINCREMENT' in s for s in env["data"]["sqlite"])
        assert _files(project) == before
        assert (project / "migrations" / SNAPSHOT).read_text(encoding="utf-8") == snapshot

    def test_text_output_lists_every_dialect(self, project):
        _with_snapshot(project)
        result = run_cli(["db", "makemigrations", "--dry-run"])
        assert result.exit_code == output.EXIT_OK
        assert "-- MySQL" in result.stdout and "-- PostgreSQL" in result.stdout and "-- SQLite" in result.stdout
        assert "`posts`" in result.stdout

    def test_no_changes(self, project):
        _with_snapshot(project)
        run_cli(["db", "makemigrations"])
        result = run_cli(["db", "makemigrations", "--dry-run", "--json"])
        assert result.envelope["data"] == {"changes": False, "mysql": [], "postgresql": [], "sqlite": [], "notes": [],
                                           "drops": []}

    def test_no_snapshot_with_migration_files_is_a_problem(self, project):
        (project / "migrations").mkdir()
        (project / "migrations" / "20260101000000_initial.sql").write_text("", encoding="utf-8")
        result = run_cli(["db", "makemigrations", "--dry-run", "--json"])
        assert result.exit_code == output.EXIT_PROBLEMS
        env = result.envelope
        assert env["ok"] is False and env["data"] is None
        assert [p["code"] for p in env["problems"]] == ["no_snapshot"]

    def test_runs_from_a_subdirectory(self, project, monkeypatch):
        _with_snapshot(project)
        monkeypatch.chdir(project / "models")
        result = run_cli(["db", "makemigrations", "--dry-run", "--json"])
        assert result.envelope["data"]["changes"] is True
        assert not (project / "models" / "migrations").exists()

    def test_json_without_dry_run_is_a_usage_error(self, project):
        _with_snapshot(project)
        before = _files(project)
        result = run_cli(["db", "makemigrations", "--json"])
        assert result.exit_code == output.EXIT_USAGE
        assert _files(project) == before

    def test_outside_a_project(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        result = run_cli(["db", "makemigrations", "--dry-run", "--json"])
        assert result.exit_code == output.EXIT_USAGE
        assert result.envelope["problems"][0]["code"] == "not_a_project"

    def test_no_secret_leaks(self, project):
        for args in (["--dry-run"], ["--dry-run", "--json"]):
            assert_no_leak(run_cli(["db", "makemigrations", *args]))
        _with_snapshot(project)
        for args in (["--dry-run"], ["--dry-run", "--json"]):
            assert_no_leak(run_cli(["db", "makemigrations", *args]))


class TestCombinedFileInModelsDir:
    """Regression: models/models.json as a standalone combined file must
    not be silently ignored, proposing to drop all developer tables."""

    def _make_project(self, root):
        (root / "models").mkdir(parents=True)
        models = {
            "posts": {"table": "posts", "schema": {"title": {"type": "string"}}},
            "articles": {"table": "articles", "schema": {"body": {"type": "string"}}},
        }
        (root / "models" / "models.json").write_text(json.dumps(models), encoding="utf-8")
        (root / "kirak.json").write_text(json.dumps({
            "database": {"type": "mysql", "host": "127.0.0.1", "port": 1, "name": "test", "user": "app"},
        }), encoding="utf-8")
        (root / ".env").write_text("DB_PASSWORD=x\nKIRAK_AUTH_JWT_SECRET_KEY=x\n", encoding="utf-8")
        return root, models

    def test_no_tables_dropped_when_snapshot_matches(self, tmp_path, monkeypatch):
        root, models = self._make_project(tmp_path / "proj")
        monkeypatch.chdir(root)
        _with_snapshot(root, models)
        result = run_cli(["db", "makemigrations", "--dry-run", "--json"])
        assert result.exit_code == output.EXIT_OK
        data = result.envelope["data"]
        removed = [n for n in data["notes"] if "REMOVED" in n]
        assert not any("posts" in n or "articles" in n for n in removed)

    def test_new_model_detected_in_combined_file(self, tmp_path, monkeypatch):
        root, _ = self._make_project(tmp_path / "proj")
        monkeypatch.chdir(root)
        _with_snapshot(root, {"posts": {"table": "posts", "schema": {"title": {"type": "string"}}}})
        result = run_cli(["db", "makemigrations", "--dry-run", "--json"])
        assert result.exit_code == output.EXIT_OK
        data = result.envelope["data"]
        assert data["changes"] is True
        assert any("articles" in s for s in data["mysql"])
        removed = [n for n in data["notes"] if "REMOVED" in n]
        assert not any("posts" in n for n in removed)

    def test_column_change_detected_in_combined_file(self, tmp_path, monkeypatch):
        """ALTER TABLE is generated when a field is added to an existing model
        in a models/models.json layout."""
        root = tmp_path / "proj"
        (root / "models").mkdir(parents=True)
        (root / "kirak.json").write_text(json.dumps({
            "database": {"type": "mysql", "host": "127.0.0.1", "port": 1, "name": "test", "user": "app"},
        }), encoding="utf-8")
        (root / ".env").write_text("DB_PASSWORD=x\nKIRAK_AUTH_JWT_SECRET_KEY=x\n", encoding="utf-8")
        monkeypatch.chdir(root)
        # Snapshot: posts has only title
        _with_snapshot(root, {"posts": {"table": "posts", "schema": {"title": {"type": "string"}}}})
        # Current state: posts now also has body
        (root / "models" / "models.json").write_text(json.dumps({
            "posts": {"table": "posts", "schema": {
                "title": {"type": "string"},
                "body": {"type": "string"},
            }},
        }), encoding="utf-8")

        result = run_cli(["db", "makemigrations", "--dry-run", "--json"])

        assert result.exit_code == output.EXIT_OK
        data = result.envelope["data"]
        assert data["changes"] is True
        assert any("ADD COLUMN" in s and "body" in s for s in data["mysql"])
        assert not any("DROP" in s or "REMOVED" in s for s in data["mysql"])

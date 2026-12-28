# SPDX-License-Identifier: Apache-2.0
"""kirak run: serves the project with uvicorn (uvicorn.run is replaced, so nothing listens)."""
import importlib.util
import json
import os
import sqlite3

import pytest
import uvicorn

from tests.test_cli.leak_harness import run_cli


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "shop"
    (root / "models").mkdir(parents=True)
    (root / "kirak.json").write_text("{}", encoding="utf-8")
    (root / "main.py").write_text("app = None\n", encoding="utf-8")
    monkeypatch.chdir(root / "models")  # any folder inside the project
    monkeypatch.delenv("PORT", raising=False)
    return root


@pytest.fixture
def served(monkeypatch):
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append((app, kwargs)))
    return calls


def test_defaults_are_local_development_with_reload(project, served):
    result = run_cli(["run"])
    assert result.exit_code == 0, result.stderr
    [(app, kwargs)] = served
    assert app == "main:app"
    assert (kwargs["host"], kwargs["port"], kwargs["reload"], kwargs["workers"]) == ("127.0.0.1", 8000, True, None)
    assert kwargs["reload_dirs"] == [str(project)]
    assert "logs/*" in kwargs["reload_excludes"] and "var/*" in kwargs["reload_excludes"]
    assert kwargs["app_dir"] == str(project)


def test_options_are_passed_through(project, served):
    result = run_cli(["run", "--host", "0.0.0.0", "--port", "9000", "--no-reload", "--app", "main:app"])
    assert result.exit_code == 0, result.stderr
    [(_, kwargs)] = served
    assert (kwargs["host"], kwargs["port"], kwargs["reload"]) == ("0.0.0.0", 9000, False)
    assert kwargs["reload_dirs"] is None


def test_workers_turn_reload_off(project, served):
    assert run_cli(["run", "--workers", "4"]).exit_code == 0
    [(_, kwargs)] = served
    assert (kwargs["workers"], kwargs["reload"]) == (4, False)


def test_the_port_comes_from_the_port_variable(project, served, monkeypatch):
    monkeypatch.setenv("PORT", "8080")
    assert run_cli(["run"]).exit_code == 0
    assert served[0][1]["port"] == 8080
    assert run_cli(["run", "--port", "9000"]).exit_code == 0
    assert served[1][1]["port"] == 9000


def test_a_port_variable_that_is_not_a_number_is_refused(project, served, monkeypatch):
    monkeypatch.setenv("PORT", "web")
    result = run_cli(["run"])
    assert result.exit_code == 2
    assert "PORT='web' is not a port number" in result.stderr
    assert served == []


def test_outside_a_project_it_says_so(tmp_path, served, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = run_cli(["run"])
    assert result.exit_code == 2
    assert "No Kirak project found" in result.stderr
    assert served == []


def test_a_missing_app_module_is_named(project, served):
    (project / "main.py").unlink()
    result = run_cli(["run"])
    assert result.exit_code == 2
    assert "main.py not found" in result.stderr
    assert served == []


def test_without_uvicorn_it_says_how_to_install_it(project, served, monkeypatch):
    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: None if name == "uvicorn" else real(name, *a))
    result = run_cli(["run"])
    assert result.exit_code == 2
    assert 'pip install "uvicorn[standard]"' in result.stderr
    assert served == []


# ----- Migrations at start: warned about, applied only with --migrate

TAGS = {"table": "tags", "schema": {"name": {"type": "string", "max_length": 50}}, "indexes": [{"columns": ["name"]}]}


@pytest.fixture
def sqlite_project(project):
    (project / "kirak.json").write_text('{"database": {"type": "sqlite", "name": "app.db"}}', encoding="utf-8")
    (project / "models" / "tags.json").write_text(json.dumps(TAGS), encoding="utf-8")
    return project


def _tables(root):
    with sqlite3.connect(root / "app.db") as conn:
        return {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def test_models_without_a_migration_are_warned_about(sqlite_project, served):
    result = run_cli(["run"])
    assert result.exit_code == 0 and len(served) == 1
    assert "no migration covers" in result.stderr and "kirak db makemigrations" in result.stderr


def test_pending_files_are_named_and_the_database_is_not_changed(sqlite_project, served):
    assert run_cli(["db", "makemigrations"]).exit_code == 0

    result = run_cli(["run"])

    assert result.exit_code == 0 and len(served) == 1
    assert "_initial" in result.stderr and "kirak db migrate" in result.stderr
    assert _tables(sqlite_project) == set()


def test_migrate_applies_the_pending_files_before_serving(sqlite_project, served):
    assert run_cli(["db", "makemigrations"]).exit_code == 0

    result = run_cli(["run", "--migrate"])

    assert result.exit_code == 0 and len(served) == 1
    assert "1 applied, 0 already applied." in result.stdout and "tags" in _tables(sqlite_project)
    up_to_date = run_cli(["run"])
    assert "warn" not in up_to_date.stderr


def test_migrate_never_writes_a_migration(sqlite_project, served):
    result = run_cli(["run", "--migrate"])
    assert "no migration covers" in result.stderr
    assert not list((sqlite_project / "migrations").glob("*.sql"))


def test_a_failed_migrate_does_not_serve(sqlite_project, served):
    assert run_cli(["db", "makemigrations"]).exit_code == 0
    (sqlite_project / "migrations" / "29990101000000_bad.sql").write_text(
        "-- BEGIN:SQLITE\nALTER TABLE nope ADD COLUMN x INT;\n-- END:SQLITE\n", encoding="utf-8")
    result = run_cli(["run", "--migrate"])
    assert result.exit_code == 1 and served == []


def test_a_database_that_cannot_be_read_does_not_stop_the_start(sqlite_project, served, monkeypatch):
    from kirak.cli import runner

    async def unreachable(migrations_dir):
        raise ConnectionError("Connect call failed")

    assert run_cli(["db", "makemigrations"]).exit_code == 0
    monkeypatch.setattr(runner, "pending_files", unreachable)
    result = run_cli(["run"])
    assert result.exit_code == 0 and len(served) == 1
    assert "not checked for pending migrations: Connect call failed" in result.stderr


def test_the_check_leaves_the_environment_to_the_app(sqlite_project, served, monkeypatch):
    """A reloaded app reads the edited .env, not values it inherited from this process."""
    monkeypatch.delenv("DB_PASSWORD", raising=False)
    (sqlite_project / ".env").write_text("DB_PASSWORD=first\n", encoding="utf-8")
    (sqlite_project / "migrations").mkdir()
    assert run_cli(["run"]).exit_code == 0
    assert "DB_PASSWORD" not in os.environ

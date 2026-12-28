# SPDX-License-Identifier: Apache-2.0
"""`kirak db`: what its commands tell the developer when something needs a hand."""
import json
import os

import asyncmy
import asyncpg
import pytest

from kirak.cli.commands import db
from tests.test_cli.leak_harness import run_cli, secret_project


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


def _fake_migrate(result=None, error=None):
    async def fake(migrations_dir):
        if error:
            raise error
        return result
    return fake


class TestMigrate:
    def test_a_refusal_is_an_error_block_with_its_code(self, project, monkeypatch):
        from kirak.core.problems import CommandError
        monkeypatch.setattr(db, "run_migrate", _fake_migrate(error=CommandError(
            "migration_modified", "Edited after they were applied: 0001_initial.", hint="Put it back.")))
        result = run_cli(["db", "migrate"])
        assert result.exit_code == 1 and result.stdout == ""
        assert result.stderr.splitlines() == ["error  Edited after they were applied: 0001_initial.",
                                              "       Put it back.", "       Code: migration_modified"]

    def test_no_warning_when_nothing_was_edited(self, project, monkeypatch):
        monkeypatch.setattr(db, "run_migrate", _fake_migrate((1, 1, [])))
        result = run_cli(["db", "migrate"])
        assert result.stdout.strip() == "1 applied, 1 already applied." and result.stderr == ""


class TestVersions:
    """Applied migrations are recorded by version, so two files must never share one."""

    def test_a_new_version_comes_after_every_existing_file(self, tmp_path):
        (tmp_path / "29990101000000_from_a_fast_clock.sql").write_text("", encoding="utf-8")
        assert db._migration_version(tmp_path) == "29990101000001"

    def test_two_versions_made_in_one_second_differ(self, tmp_path):
        first = db._migration_version(tmp_path)
        (tmp_path / f"{first}_initial.sql").write_text("", encoding="utf-8")
        assert db._migration_version(tmp_path) > first

    def test_migrate_refuses_two_files_with_one_version(self, tmp_path):
        from kirak.cli.runner import _migration_files
        for name in ("20260101000000_a.sql", "20260101000000_b.sql"):
            (tmp_path / name).write_text("", encoding="utf-8")
        with pytest.raises(ValueError, match="20260101000000_a.sql and 20260101000000_b.sql"):
            _migration_files(tmp_path)


class TestMissingDatabase:
    """A database that was never created gets a hint saying to create it."""

    @pytest.mark.parametrize("message", [
        "(1049, \"Unknown database 'leaks'\")",          # MySQL
        'database "leaks" does not exist',               # PostgreSQL
    ])
    def test_migrate_says_to_create_the_database(self, project, monkeypatch, message):
        monkeypatch.setattr(db, "run_migrate", _fake_migrate(error=ConnectionError(message)))
        result = run_cli(["db", "migrate"])
        assert result.exit_code == 1
        assert "CREATE DATABASE leaks;" in result.stderr

    def test_other_errors_get_no_hint(self, project, monkeypatch):
        monkeypatch.setattr(db, "run_migrate", _fake_migrate(error=ConnectionError("Access denied")))
        assert "CREATE DATABASE" not in run_cli(["db", "migrate"]).stderr


def _refuse(*args, **kwargs):
    raise ConnectionRefusedError(111, "Connect call failed ('127.0.0.1', 1)")


def _use_database(root, **database):
    config = json.loads((root / "kirak.json").read_text(encoding="utf-8"))
    config["database"].update(database)
    (root / "kirak.json").write_text(json.dumps(config), encoding="utf-8")


class TestConnectionHints:
    """A failed connection names its cause once, then says where it tried."""

    @pytest.mark.parametrize("db_type, module", [("postgres", asyncpg), ("mysql", asyncmy)])
    def test_a_refused_connection_names_the_server(self, project, monkeypatch, db_type, module):
        _use_database(project, type=db_type)
        monkeypatch.setattr(module, "create_pool", _refuse)
        result = run_cli(["db", "migrate"])
        assert result.exit_code == 1
        assert result.stderr.count("Connect call failed") == 1
        assert "Could not reach the database server at 127.0.0.1:1" in result.stderr

    @pytest.mark.parametrize("message", [
        "(2003, \"Can't connect to MySQL server on '127.0.0.1' ([Errno 111] Connection refused)\")",
        "[WinError 1225] The remote computer refused the network connection",
    ])
    def test_each_driver_wording_of_a_refusal_gets_the_hint(self, project, monkeypatch, message):
        monkeypatch.setattr(db, "run_migrate", _fake_migrate(error=ConnectionError(message)))
        assert "Could not reach the database server at 127.0.0.1:1" in run_cli(["db", "migrate"]).stderr

    @pytest.mark.parametrize("message", [
        "Failed to connect to PostgreSQL: password authentication failed for user \"app\"",
        "Failed to connect to MySQL: (1045, \"Access denied for user 'app'@'localhost' (using password: YES)\")",
    ])
    def test_a_refused_login_names_the_server_and_user(self, project, monkeypatch, message):
        monkeypatch.setattr(db, "get_status", _fake_migrate(error=ConnectionError(message)))
        stderr = run_cli(["db", "status"]).stderr
        assert "server at 127.0.0.1:1 refused the login of user 'app'" in stderr
        assert "DB_PASSWORD" in stderr
        assert "Code: db_auth_failed" in stderr

    def test_a_missing_privilege_is_not_a_failed_login(self, project, monkeypatch):
        message = "(1044, \"Access denied for user 'app'@'%' to database 'leaks'\")"
        monkeypatch.setattr(db, "run_migrate", _fake_migrate(error=ConnectionError(message)))
        assert "refused the login" not in run_cli(["db", "migrate"]).stderr

    def test_a_sqlite_file_that_cannot_be_opened_names_the_file(self, project):
        _use_database(project, type="sqlite", name="missing/app.db")
        result = run_cli(["db", "migrate"])
        assert result.exit_code == 1
        assert result.stderr.count("unable to open database file") == 1
        assert "Could not open the SQLite database file missing/app.db" in result.stderr


class TestErrorBlocks:
    """Database errors and refusals are error blocks: the cause, what to do, the code."""

    def test_a_refused_connection_is_one_block(self, project, monkeypatch):
        monkeypatch.setattr(db, "run_migrate", _fake_migrate(error=ConnectionRefusedError(
            111, "Connect call failed ('127.0.0.1', 1)")))
        assert run_cli(["db", "migrate"]).stderr.splitlines() == [
            "error  [Errno 111] Connect call failed ('127.0.0.1', 1)",
            "       Could not reach the database server at 127.0.0.1:1: check that it is running and that "
            "database.host and database.port in kirak.json are right.",
            "       Code: db_unreachable",
        ]

    def test_a_failed_migrate_has_no_ansi_codes_off_a_terminal(self, project, monkeypatch):
        """Kirak Studio reads the text tail of `kirak db migrate`."""
        monkeypatch.delenv("FORCE_COLOR", raising=False)
        monkeypatch.setattr(db, "run_migrate", _fake_migrate(error=ConnectionError("Access denied")))
        result = run_cli(["db", "migrate"])
        assert "\x1b" not in result.stdout + result.stderr
        assert result.stderr.splitlines()[-2:] == ["error  Access denied", "       Code: command_failed"]

    def test_an_id_type_refusal_puts_the_fix_under_the_cause(self, project, monkeypatch):
        from kirak.cli.diff import id_type_refusals
        problems = id_type_refusals({"posts": {"id_type": "integer"}}, {"posts": {"id_type": "uuid7"}})
        monkeypatch.setattr(db, "_diff", lambda review=False: {"problems": problems})
        result = run_cli(["db", "makemigrations"])
        assert result.exit_code == 1
        assert result.stderr.splitlines() == [
            "error  posts: id_type changed from 'integer' to 'uuid7'; a table's id cannot change between "
            "integer and UUID.",
            "       To keep the table, set \"id_type\": \"integer\" in the model (Kirak's own tables cannot be kept).",
            "       Or, in development, run `kirak db reset --force`, delete migrations/ and run `kirak db makemigrations` and "
            "`kirak db migrate`.",
            "       Code: unsafe_change",
        ]

    def test_migration_files_without_a_snapshot_say_to_restore_it(self, project):
        (project / "migrations").mkdir()
        (project / "migrations" / "20260101000000_initial.sql").write_text("", encoding="utf-8")
        result = run_cli(["db", "makemigrations"])
        assert result.exit_code == 1
        assert result.stderr.splitlines()[-3:] == [
            "error  migrations/ has migration files but no models_snapshot.json.",
            "       Restore the snapshot (for example with git): without it the next migration would create every "
            "table again.",
            "       Code: no_snapshot",
        ]

    def test_reset_without_force(self, project):
        result = run_cli(["db", "reset"])
        assert result.exit_code == 1
        assert result.stderr.splitlines() == ["error  This would drop ALL tables, and cannot be undone.",
                                              "       Pass --force to confirm."]

    def test_a_database_error_is_masked(self, project, monkeypatch):
        from tests.test_cli.leak_harness import CANARY_DB_PASSWORD
        monkeypatch.setattr(db, "get_status", _fake_migrate(error=ConnectionError(f"bad {CANARY_DB_PASSWORD}")))
        assert CANARY_DB_PASSWORD not in run_cli(["db", "status"]).stderr
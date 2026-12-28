# SPDX-License-Identifier: Apache-2.0
"""`kirak db` on a SQLite project, end to end: the generated SQLite DDL applies, a model
change migrates, and reset drops everything. No server needed."""
import json
import sqlite3

import pytest

from kirak.cli import output
from tests.test_cli.leak_harness import first_migration, run_cli


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert run_cli(["new", "demo", "--database", "sqlite"]).exit_code == 0
    root = tmp_path / "demo"
    monkeypatch.chdir(root)
    return root


def _tables(root):
    with sqlite3.connect(root / "demo.db") as conn:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")
        return {name for (name,) in rows}


def _columns(root, table):
    with sqlite3.connect(root / "demo.db") as conn:
        return {row[1]: row[2] for row in conn.execute(f'PRAGMA table_info("{table}")')}


def _edit_posts(root, change):
    path = root / "models" / "posts.json"
    model = json.loads(path.read_text(encoding="utf-8"))
    change(model["schema"])
    path.write_text(json.dumps(model), encoding="utf-8")


def test_the_first_migration_creates_every_table_with_the_declared_types(project):
    first_migration()
    assert {"posts", "users", "kirak_migrations", "kirak_rate_limits"} <= _tables(project)
    columns = _columns(project, "posts")
    assert columns["id"] == "CHAR(36)" and columns["created_at"] == "TIMESTAMP"
    migration = next((project / "migrations").glob("*_initial.sql")).read_text(encoding="utf-8")
    assert "-- BEGIN:SQLITE" in migration and "-- BEGIN:MYSQL" in migration and "-- BEGIN:POSTGRESQL" in migration


def test_a_new_field_migrates_and_a_changed_one_is_refused_or_reviewed(project):
    # the first migration, then another within the same second (they shared a version)
    first_migration()
    _edit_posts(project, lambda schema: schema.update(views={"type": "integer", "default": 0}))
    assert run_cli(["db", "makemigrations", "views"]).exit_code == 0
    assert run_cli(["db", "migrate"]).stdout.strip() == "1 applied, 1 already applied."
    assert _columns(project, "posts")["views"] == "INTEGER"

    # Strict: MySQL and PostgreSQL cannot change the type safely, so the one file refuses it.
    _edit_posts(project, lambda schema: schema["views"].update(type="decimal"))
    refused = run_cli(["db", "makemigrations", "views_decimal"])
    assert refused.exit_code == 1 and "Code: unsafe_change" in refused.stderr and "--review" in refused.stderr

    preview = run_cli(["db", "makemigrations", "--dry-run", "--json", "--review"]).envelope["data"]
    assert any("SQLite cannot change" in statement for statement in preview["sqlite"])
    assert run_cli(["db", "makemigrations", "views_decimal", "--review"]).exit_code == 0
    assert run_cli(["db", "migrate"]).exit_code == 0  # the note is a comment: nothing to run
    status = run_cli(["db", "status"])
    assert status.exit_code == 0 and "pending" not in status.stdout


def test_makemigrations_labels_its_outcome(project):
    """The success lines had no `ok` label, unlike the other commands."""
    created = run_cli(["db", "makemigrations"])
    assert created.exit_code == 0, created.stderr
    lines = created.stdout.rstrip("\n").split("\n")
    assert lines[0].startswith("ok     Created ") and lines[0].endswith("_initial.sql")
    assert lines[-1] == "       Snapshot updated."
    assert all(line.startswith("       ") for line in lines[1:])

    unchanged = run_cli(["db", "makemigrations"])
    assert unchanged.stdout == "ok     No changes detected -- models match the snapshot.\n"


def test_a_dropped_column_is_applied_by_a_rebuild(project):
    first_migration()
    with sqlite3.connect(project / "demo.db") as conn:
        conn.execute("INSERT INTO posts (id, title, user_id) VALUES ('p1', 'kept', 'u1')")
    _edit_posts(project, lambda schema: schema.update(views={"type": "integer", "default": 0}))
    assert run_cli(["db", "makemigrations", "views"]).exit_code == 0
    assert run_cli(["db", "migrate"]).exit_code == 0

    _edit_posts(project, lambda schema: schema.pop("views"))
    refused = run_cli(["db", "makemigrations", "no_views"])
    assert refused.exit_code == 1 and "Code: drops_need_confirmation" in refused.stderr
    assert "column posts.views" in refused.stderr

    assert run_cli(["db", "makemigrations", "no_views", "--allow-data-loss"]).exit_code == 0
    assert run_cli(["db", "migrate"]).exit_code == 0
    assert "views" not in _columns(project, "posts")
    with sqlite3.connect(project / "demo.db") as conn:
        assert conn.execute("SELECT title FROM posts WHERE id = 'p1'").fetchone() == ("kept",)


def test_a_migration_without_a_sqlite_block_is_refused(project):
    first_migration()
    (project / "migrations" / "29990101000000_mysql_only.sql").write_text(
        "-- BEGIN:MYSQL\nALTER TABLE `posts` ADD COLUMN `x` INT;\n-- END:MYSQL\n", encoding="utf-8")
    result = run_cli(["db", "migrate"])
    assert result.exit_code == 1
    assert "no SQLITE block" in result.stderr


def _applied_versions(root):
    with sqlite3.connect(root / "demo.db") as conn:
        return {version for (version,) in conn.execute("SELECT version FROM kirak_migrations")}


def test_a_migration_that_fails_halfway_leaves_nothing_behind(project):
    # The file and its kirak_migrations row run in one transaction
    first_migration()
    path = project / "migrations" / "29990101000000_halfway.sql"
    path.write_text("-- BEGIN:SQLITE\nCREATE TABLE tags (id INTEGER PRIMARY KEY);\n"
                    "ALTER TABLE no_such_table ADD COLUMN x INTEGER;\n-- END:SQLITE\n", encoding="utf-8")

    assert run_cli(["db", "migrate"]).exit_code == 1
    assert "tags" not in _tables(project)
    assert "29990101000000" not in _applied_versions(project)

    # Fixed, the same file applies on the next run instead of failing on the table it left
    path.write_text("-- BEGIN:SQLITE\nCREATE TABLE tags (id INTEGER PRIMARY KEY);\n-- END:SQLITE\n", encoding="utf-8")
    assert run_cli(["db", "migrate"]).stdout.strip() == "1 applied, 1 already applied."
    assert "tags" in _tables(project) and "29990101000000" in _applied_versions(project)


def test_reset_drops_every_table(project):
    first_migration()
    result = run_cli(["db", "reset", "--force"])
    assert result.exit_code == output.EXIT_OK
    assert _tables(project) == set()


def test_migrate_text_has_no_ansi_codes_off_a_terminal(project, monkeypatch):
    """Kirak Studio reads the text tail of `kirak db migrate` and shows it to its builder."""
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    assert run_cli(["db", "makemigrations"]).exit_code == 0
    result = run_cli(["db", "migrate"])
    assert result.exit_code == 0
    assert "\x1b" not in result.stdout + result.stderr
    assert result.stdout.splitlines()[-1] == "1 applied, 0 already applied."


def test_a_hand_written_trigger_migrates_whole(project):
    # 9a.1: the ";" inside the trigger body and the string no longer cut the statements.
    first_migration()
    (project / "migrations" / "29990101000000_count_posts.sql").write_text(
        "-- BEGIN:SQLITE\nCREATE TABLE post_counts (n INTEGER);\nINSERT INTO post_counts (n) VALUES (0);\n"
        "CREATE TRIGGER count_posts AFTER INSERT ON posts BEGIN\n  UPDATE post_counts SET n = n + 1;\nEND;\n"
        "-- END:SQLITE\n", encoding="utf-8")

    assert run_cli(["db", "migrate"]).stdout.strip() == "1 applied, 1 already applied."
    with sqlite3.connect(project / "demo.db") as conn:
        conn.execute("INSERT INTO posts (id, title, user_id) VALUES ('p1', 'a;b', 'u1')")
        assert conn.execute("SELECT n FROM post_counts").fetchone() == (1,)


def _write_migration(root, name, sql):
    (root / "migrations" / name).write_text(f"-- BEGIN:SQLITE\n{sql}\n-- END:SQLITE\n", encoding="utf-8")


def test_an_edited_applied_migration_stops_migrate(project):
    # The database has what the file used to say, so nothing more runs past it.
    first_migration()
    initial = next((project / "migrations").glob("*_initial.sql"))
    initial.write_text(initial.read_text(encoding="utf-8") + "\n-- edited\n", encoding="utf-8")
    _write_migration(project, "29990101000000_tags.sql", "CREATE TABLE tags (id INTEGER PRIMARY KEY);")

    result = run_cli(["db", "migrate"])

    assert result.exit_code == 1
    assert initial.stem in result.stderr and "Code: migration_modified" in result.stderr
    assert "tags" not in _tables(project)


@pytest.mark.parametrize("sql, named", [
    ("CREATE TABLE tags (id INTEGER PRIMARY KEY);\nCOMMIT;", "'COMMIT'"),
    ("BEGIN TRANSACTION;\nCREATE TABLE tags (id INTEGER PRIMARY KEY);", "'BEGIN'"),
    ("/* note */ SAVEPOINT s1;\nCREATE TABLE tags (id INTEGER PRIMARY KEY);", "'SAVEPOINT'"),
    ("CREATE TABLE tags (id INTEGER PRIMARY KEY);\n\\connect other", "line 2 is a psql command"),
])
def test_a_pending_migration_that_controls_the_transaction_is_refused(project, sql, named):
    first_migration()
    # An earlier pending file that is fine is not applied either: every file is checked first.
    _write_migration(project, "29990101000000_ok.sql", "CREATE TABLE notes (id INTEGER PRIMARY KEY);")
    _write_migration(project, "29990101000001_bad.sql", sql)

    result = run_cli(["db", "migrate"])

    assert result.exit_code == 1
    assert "29990101000001_bad.sql" in result.stderr and named in result.stderr
    assert "Code: migration_statement_refused" in result.stderr and "Nothing was applied." in result.stderr
    assert not {"notes", "tags"} & _tables(project)


def test_an_unclosed_quote_is_refused_before_anything_runs(project):
    first_migration()
    _write_migration(project, "29990101000000_ok.sql", "CREATE TABLE notes (id INTEGER PRIMARY KEY);")
    _write_migration(project, "29990101000001_open.sql", "INSERT INTO notes (id) VALUES ('1);")

    result = run_cli(["db", "migrate"])

    assert result.exit_code == 1 and "29990101000001_open.sql" in result.stderr and "never closed" in result.stderr
    assert "notes" not in _tables(project)


def test_a_trigger_body_with_begin_and_end_is_not_transaction_control(project):
    first_migration()
    _write_migration(project, "29990101000000_trigger.sql",
                     "CREATE TABLE log (n INTEGER);\n"
                     "CREATE TRIGGER log_posts AFTER INSERT ON posts BEGIN INSERT INTO log (n) VALUES (1); END;")

    assert run_cli(["db", "migrate"]).stdout.strip() == "1 applied, 1 already applied."


@pytest.mark.parametrize("args", [[], ["--check"], ["--dry-run"]])
def test_a_snapshot_in_a_git_conflict_names_the_conflict(project, args):
    first_migration()
    snapshot = project / "migrations" / "models_snapshot.json"
    text = snapshot.read_text(encoding="utf-8")
    snapshot.write_text(text.replace("{\n", "{\n<<<<<<< HEAD\n=======\n>>>>>>> tags\n", 1), encoding="utf-8")

    result = run_cli(["db", "makemigrations", *args])

    assert result.exit_code == 1
    assert "Code: snapshot_unmerged" in result.stderr and "migrations/models_snapshot.json" in result.stderr
    assert "kirak db makemigrations --merge" in result.stderr
    assert "JSONDecodeError" not in result.stderr


@pytest.mark.parametrize("args", [[], ["--check"]])
def test_a_snapshot_that_is_not_json_names_the_file_and_line(project, args):
    first_migration()
    (project / "migrations" / "models_snapshot.json").write_text('{\n  "posts": }\n', encoding="utf-8")

    result = run_cli(["db", "makemigrations", *args])

    assert result.exit_code == 1
    assert "Code: invalid_json" in result.stderr and "migrations/models_snapshot.json" in result.stderr
    assert "line 2" in result.stderr


def test_an_applied_migration_without_its_file_is_shown_and_warned_about(project):
    first_migration()
    _write_migration(project, "29990101000000_tags.sql", "CREATE TABLE tags (id INTEGER PRIMARY KEY);")
    assert run_cli(["db", "migrate"]).exit_code == 0
    (project / "migrations" / "29990101000000_tags.sql").unlink()

    text = run_cli(["db", "status"])
    assert text.exit_code == 0
    assert text.stdout.splitlines()[-1].split()[:5] == [
        "29990101000000", "29990101000000_tags", "applied", "(FILE", "MISSING)"]

    status = run_cli(["db", "status", "--json"])
    assert status.exit_code == 0
    row = status.envelope["data"]["migrations"][-1]
    assert (row["name"], row["status"]) == ("29990101000000_tags", "applied (FILE MISSING)") and row["applied_at"]
    assert status.envelope["data"]["applied"] == 2
    problem, = status.envelope["problems"]
    assert (problem["severity"], problem["code"], problem["file"]) == (
        "warning", "migration_file_missing", "migrations/29990101000000_tags.sql")

    migrate = run_cli(["db", "migrate"])
    assert migrate.exit_code == 0 and migrate.stdout.strip() == "0 applied, 1 already applied."
    assert migrate.stderr.startswith("warn   The database has applied 29990101000000_tags, but")

# SPDX-License-Identifier: Apache-2.0
"""`kirak migration-pending`: the migration files a deploy target's database has not applied,
from the project's folder and the applied versions and checksums the target sends."""
import json
import os
import sqlite3

import pytest
from typer.testing import CliRunner

from kirak.cli import _app
from kirak.cli.runner import _file_checksum
from tests.test_cli.leak_harness import run_cli

POSTS = {"table": "posts", "schema": {"title": {"type": "string", "max_length": 100},
                                      "status": {"type": "string", "max_length": 20}},
         "indexes": [{"columns": ["title"]}]}
TAGS = {"table": "tags", "schema": {"name": {"type": "string", "max_length": 50}},
        "indexes": [{"columns": ["name"]}]}


@pytest.fixture(autouse=True)
def restore_environ():
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A project with its first migration generated, not applied anywhere."""
    root = tmp_path / "proj"
    (root / "models").mkdir(parents=True)
    (root / "kirak.json").write_text(json.dumps({"database": {"type": "sqlite", "name": "app.db"}}),
                                     encoding="utf-8")
    (root / ".env").write_text("KIRAK_AUTH_JWT_SECRET_KEY=x\n", encoding="utf-8")
    _write_models(root, posts=POSTS, tags=TAGS)
    monkeypatch.chdir(root)
    assert run_cli(["db", "makemigrations"]).exit_code == 0
    return root


def _write_models(root, **models):
    for path in (root / "models").glob("*.json"):
        path.unlink()
    for name, model in models.items():
        (root / "models" / f"{name}.json").write_text(json.dumps(model), encoding="utf-8")


def _files(root):
    return sorted((root / "migrations").glob("[0-9]*.sql"))


def _applied(*paths):
    return {path.name.split("_")[0]: _file_checksum(path.read_text(encoding="utf-8")) for path in paths}


def _pending(root, applied=None, dialect="postgresql", **extra):
    request = {"dialect": dialect, "applied": applied or {}, **extra}
    result = CliRunner().invoke(_app, ["migration-pending", "--project", str(root), "--json"],
                                input=json.dumps(request))
    return result.exit_code, json.loads(result.stdout)


def _codes(envelope):
    return [problem["code"] for problem in envelope["problems"]]


def _write_migration(root, name, sql, header=""):
    (root / "migrations" / name).write_text(
        f"{header}-- BEGIN:MYSQL\n{sql}\n-- END:MYSQL\n-- BEGIN:POSTGRESQL\n{sql}\n-- END:POSTGRESQL\n"
        f"-- BEGIN:SQLITE\n{sql}\n-- END:SQLITE\n", encoding="utf-8")


def test_a_new_database_gets_every_file(project):
    [initial] = _files(project)

    code, envelope = _pending(project)

    assert code == 0 and envelope["problems"] == []
    [entry] = envelope["data"]["pending"]
    assert entry["version"] == initial.name.split("_")[0] and entry["name"] == initial.stem
    assert entry["checksum"] == _file_checksum(initial.read_text(encoding="utf-8"))
    assert any(s.startswith('CREATE TABLE IF NOT EXISTS "posts"') for s in entry["statements"])
    assert entry["drops"] == [] and envelope["data"]["out_of_order"] == []


def test_applied_files_are_not_pending(project):
    code, envelope = _pending(project, _applied(*_files(project)))

    assert code == 0 and envelope["data"] == {"pending": [], "out_of_order": []}


def test_the_checksums_kirak_db_migrate_records_match(project):
    # The contract: a target that recorded files as kirak db migrate does sees nothing pending.
    assert run_cli(["db", "migrate"]).exit_code == 0
    with sqlite3.connect(project / "app.db") as conn:
        applied = dict(conn.execute("SELECT version, checksum FROM kirak_migrations"))

    code, envelope = _pending(project, applied, dialect="sqlite")

    assert code == 0 and envelope["data"]["pending"] == []


def test_drops_come_from_the_header(project):
    applied = _applied(*_files(project))
    posts = {**POSTS, "schema": {"title": POSTS["schema"]["title"]}}
    _write_models(project, posts=posts)
    assert run_cli(["db", "makemigrations", "drops", "--allow-data-loss"]).exit_code == 0

    code, envelope = _pending(project, applied)

    assert code == 0
    [entry] = envelope["data"]["pending"]
    assert sorted(entry["drops"]) == ["column posts.status", "table tags"]
    assert any("DROP COLUMN" in s for s in entry["statements"])


def test_models_without_a_migration_are_refused(project):
    _write_models(project, posts={**POSTS, "schema": {**POSTS["schema"], "views": {"type": "integer"}}}, tags=TAGS)

    code, envelope = _pending(project)

    assert code == 1 and _codes(envelope) == ["models_not_migrated"]


def test_an_edited_applied_file_is_refused(project):
    [initial] = _files(project)
    applied = _applied(initial)
    initial.write_text(initial.read_text(encoding="utf-8") + "\n-- edited\n", encoding="utf-8")

    code, envelope = _pending(project, applied)

    assert code == 1 and _codes(envelope) == ["migration_modified"]
    assert envelope["problems"][0]["file"] == f"migrations/{initial.name}"


def test_a_database_ahead_of_the_folder_is_refused(project):
    applied = {**_applied(*_files(project)), "29990101000000": "0123456789abcdef"}

    code, envelope = _pending(project, applied)

    assert code == 1 and _codes(envelope) == ["migrations_behind"]
    assert "29990101000000" in envelope["problems"][0]["message"]
    assert "pull first" in envelope["problems"][0]["hint"]


def test_a_file_older_than_the_newest_applied_one_is_out_of_order(project):
    _write_migration(project, "29990101000002_newer.sql", "CREATE TABLE b (id INT);")
    applied = _applied(*_files(project))
    _write_migration(project, "29990101000001_older.sql", "CREATE TABLE a (id INT);")

    code, envelope = _pending(project, applied)

    assert code == 0
    assert [e["version"] for e in envelope["data"]["pending"]] == ["29990101000001"]
    assert envelope["data"]["out_of_order"] == ["29990101000001"]


@pytest.mark.parametrize("sql, header, code_name", [
    ("CREATE TABLE a (id INT);", "-- kirak: needs review\n", "migration_needs_review"),
    ("CREATE TABLE a (id INT);\nCOMMIT;", "", "migration_statement_refused"),
    ("CREATE TABLE a (id INT);\n\\i other.sql", "", "migration_statement_refused"),
    ("INSERT INTO a VALUES ('open);", "", "migration_unreadable"),
])
def test_a_pending_file_that_cannot_run_is_refused(project, sql, header, code_name):
    applied = _applied(*_files(project))
    _write_migration(project, "29990101000000_bad.sql", sql, header)

    code, envelope = _pending(project, applied)

    assert code == 1 and _codes(envelope) == [code_name]
    assert envelope["problems"][0]["file"] == "migrations/29990101000000_bad.sql"
    assert envelope["data"]["pending"] == []


def test_a_postgresql_function_is_one_statement(project):
    applied = _applied(*_files(project))
    function = "CREATE FUNCTION touch() RETURNS trigger AS $$ BEGIN NEW.n = 1; RETURN NEW; END $$ LANGUAGE plpgsql"
    _write_migration(project, "29990101000000_fn.sql", f"{function};")

    code, envelope = _pending(project, applied)

    assert code == 0 and envelope["data"]["pending"][0]["statements"] == [function]


# ----- An older version on a database that is ahead of it (baseline)


def _on_a_newer_database(root, allow_data_loss=False, **newer):
    """Migrate root to the newer models, then put its files back as they were: (the versions applied, the
    newer version's snapshot)."""
    older = {path: path.read_bytes() for folder in ("models", "migrations") for path in (root / folder).iterdir()}
    _write_models(root, **newer)
    flags = ["--allow-data-loss"] if allow_data_loss else []
    assert run_cli(["db", "makemigrations", "newer", *flags]).exit_code == 0
    applied = _applied(*_files(root))
    baseline = json.loads((root / "migrations" / "models_snapshot.json").read_text(encoding="utf-8"))
    for folder in ("models", "migrations"):
        for path in (root / folder).iterdir():
            path.unlink()
    for path, content in older.items():
        path.write_bytes(content)
    return applied, baseline


def _with_fields(model, **fields):
    return {**model, "schema": {**model["schema"], **fields}}


def test_an_older_version_whose_models_fit_the_newer_database_is_accepted(project):
    applied, baseline = _on_a_newer_database(
        project, posts=_with_fields(POSTS, views={"type": "integer"}), tags=TAGS,
        notes={"table": "notes", "schema": {"body": {"type": "text", "required": True}}})

    assert _codes(_pending(project, applied)[1]) == ["migrations_behind"]

    code, envelope = _pending(project, applied, baseline=baseline)
    assert code == 0 and envelope["data"] == {"pending": [], "out_of_order": []}


def test_an_older_version_that_needs_what_the_database_dropped_is_refused(project):
    applied, baseline = _on_a_newer_database(
        project, allow_data_loss=True, posts={**POSTS, "schema": {"title": POSTS["schema"]["title"]}})

    code, envelope = _pending(project, applied, baseline=baseline)

    assert code == 1 and set(_codes(envelope)) == {"older_version_unfit"}
    messages = [problem["message"] for problem in envelope["problems"]]
    assert any("posts.status" in message for message in messages) and any("tags" in message for message in messages)


@pytest.mark.parametrize("posts", [
    _with_fields(POSTS, title={"type": "string", "max_length": 50}),     # a title the old code accepts may not fit
    _with_fields(POSTS, region={"type": "string", "max_length": 9, "required": True}),  # its inserts leave it out
], ids=["changed", "new required"])
def test_an_older_version_the_newer_columns_would_break_is_refused(project, posts):
    applied = {**_applied(*_files(project)), "29990101000000": "0123456789abcdef"}
    baseline = json.loads((project / "migrations" / "models_snapshot.json").read_text(encoding="utf-8"))
    baseline["posts"] = {**baseline["posts"], "schema": posts["schema"]}

    code, envelope = _pending(project, applied, baseline=baseline)

    assert code == 1 and _codes(envelope) == ["older_version_unfit"]


def test_the_baseline_also_covers_a_kirak_table_the_older_folder_has_no_migration_for(project):
    """After a Kirak upgrade the older version's snapshot lacks a Kirak table the newer one's migration made."""
    snapshot = project / "migrations" / "models_snapshot.json"
    baseline = json.loads(snapshot.read_text(encoding="utf-8"))
    older = {name: model for name, model in baseline.items() if name != "users"}
    assert older != baseline
    snapshot.write_text(json.dumps(older), encoding="utf-8")
    applied = {**_applied(*_files(project)), "29990101000000": "0123456789abcdef"}

    code, envelope = _pending(project, applied, baseline=baseline)

    assert code == 0 and envelope["problems"] == []


def test_a_baseline_changes_nothing_when_the_database_is_not_ahead(project):
    _write_models(project, posts=_with_fields(POSTS, views={"type": "integer"}), tags=TAGS)

    code, envelope = _pending(project, _applied(*_files(project)), baseline={})

    assert code == 1 and _codes(envelope) == ["models_not_migrated"]


@pytest.mark.parametrize("request_fields", [
    {"applied": {}},                                       # no dialect
    {"dialect": "oracle"},
    {"dialect": "sqlite", "applied": ["20260101000000"]},
    {"dialect": "sqlite", "applied": {"20260101000000": 1}},
    {"dialect": "sqlite", "baseline": ["posts"]},
    {"dialect": "sqlite", "baseline": {"posts": "title"}},
])
def test_a_bad_request_is_a_usage_error(project, request_fields):
    result = CliRunner().invoke(_app, ["migration-pending", "--project", str(project), "--json"],
                                input=json.dumps(request_fields))
    assert result.exit_code == 2
    assert _codes(json.loads(result.stdout)) == ["bad_argument"]


def test_the_project_must_be_the_folder_itself(project):
    result = CliRunner().invoke(_app, ["migration-pending", "--project", str(project / "models"), "--json"],
                                input=json.dumps({"dialect": "sqlite"}))
    assert result.exit_code == 2 and _codes(json.loads(result.stdout)) == ["not_a_project"]

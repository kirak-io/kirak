# SPDX-License-Identifier: Apache-2.0
"""`kirak db makemigrations`: strict by default (the file runs exactly as written), `--review` to
draft what strict refuses as commented SQL, `--allow-data-loss` to write drops."""
import json
import os

import pytest

from kirak.cli import output
from kirak.cli import migration_diff
from kirak.cli.ddl import DIALECTS, generate_migration_sql
from kirak.cli.renames import stripped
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
    """A project whose snapshot holds POSTS and TAGS: every test changes the models from there."""
    root = tmp_path / "proj"
    (root / "models").mkdir(parents=True)
    (root / "kirak.json").write_text(json.dumps({"database": {"type": "sqlite", "name": "app.db"}}),
                                     encoding="utf-8")
    (root / ".env").write_text("KIRAK_AUTH_JWT_SECRET_KEY=x\n", encoding="utf-8")
    _write_models(root, posts=POSTS, tags=TAGS)
    monkeypatch.chdir(root)
    (root / "migrations").mkdir()
    (root / "migrations" / "models_snapshot.json").write_text(
        json.dumps(stripped(migration_diff._load_project_models(root))), encoding="utf-8")
    return root


def _write_models(root, **models):
    for path in (root / "models").glob("*.json"):
        path.unlink()
    for name, model in models.items():
        (root / "models" / f"{name}.json").write_text(json.dumps(model), encoding="utf-8")


def _posts(**schema):
    return {**POSTS, "schema": {**POSTS["schema"], **schema}}


def _migration(root):
    files = sorted((root / "migrations").glob("[0-9]*.sql"))
    assert len(files) == 1, files
    return files[0].read_text(encoding="utf-8")


def _blocks(content):
    from kirak.cli.sql_split import _extract_block
    return {dialect: _extract_block(content, dialect) for dialect in DIALECTS}


def _commented_sql(block):
    return [line for line in block.splitlines() if line.lstrip().startswith("--")]


class TestStrict:
    def test_every_block_runs_as_written(self, project):
        posts = _posts(views={"type": "integer", "default": 0})
        del posts["schema"]["status"]
        posts["indexes"] = [{"columns": ["title"]}, {"columns": ["views"]}]
        _write_models(project, posts=posts)

        result = run_cli(["db", "makemigrations", "changes", "--allow-data-loss"])

        assert result.exit_code == 0, result.stderr
        blocks = _blocks(_migration(project))
        for dialect, block in blocks.items():
            assert _commented_sql(block) == [], dialect
        assert "DROP COLUMN `status`" in blocks["mysql"] and 'DROP TABLE IF EXISTS "tags"' in blocks["postgresql"]
        assert "ADD COLUMN `views`" in blocks["mysql"] and "idx_posts_views" in blocks["mysql"]

    def test_the_header_names_every_drop(self, project):
        posts = _posts()
        del posts["schema"]["status"]
        _write_models(project, posts=posts)

        assert run_cli(["db", "makemigrations", "drops", "--allow-data-loss"]).exit_code == 0

        header = _migration(project).split("-- BEGIN:")[0].splitlines()
        assert "-- + DROP: posts.status" in header and "-- + DROP: tags" in header
        assert not any("commented out" in line for line in header)
        assert migration_diff.REVIEW_LINE not in "\n".join(header)

    def test_drops_need_allow_data_loss(self, project):
        _write_models(project, posts=POSTS)
        snapshot = (project / "migrations" / "models_snapshot.json").read_text(encoding="utf-8")

        result = run_cli(["db", "makemigrations", "drop_tags"])

        assert result.exit_code == 1
        assert "table tags" in result.stderr and "--allow-data-loss" in result.stderr
        assert "Code: drops_need_confirmation" in result.stderr
        assert list((project / "migrations").glob("[0-9]*.sql")) == []
        assert (project / "migrations" / "models_snapshot.json").read_text(encoding="utf-8") == snapshot

    def test_a_sqlite_drop_rebuilds_the_table(self, project):
        posts = _posts()
        del posts["schema"]["status"]
        _write_models(project, posts=posts, tags=TAGS)

        assert run_cli(["db", "makemigrations", "drop_status", "--allow-data-loss"]).exit_code == 0

        content = _migration(project)
        sqlite = _blocks(content)["sqlite"]
        assert "DROP COLUMN" not in sqlite
        assert 'INSERT INTO "posts__kirak_new"' in sqlite and 'ALTER TABLE "posts__kirak_new" RENAME TO "posts"' in sqlite
        assert "TABLE REBUILT (SQLite): posts (status dropped)" in content
        assert "-- + DROP: posts.status" in content

    @pytest.mark.parametrize("change, named", [
        (lambda s: s["title"].update(type="text"), "posts.title: 'type'"),
        (lambda s: s["title"].update(required=True), "posts.title: 'required'"),
        (lambda s: s["title"].update(default="x"), "posts.title: 'default'"),
        (lambda s: s["title"].update(unique=True), "posts.title: 'unique'"),
        (lambda s: s["title"].update(max_length=50), "posts.title: 'max_length'"),
        (lambda s: s.update(rating={"type": "integer", "required": True}), "posts.rating: a new required field"),
    ])
    def test_an_unsafe_change_is_refused_naming_the_field(self, project, change, named):
        posts = _posts()
        posts["schema"] = json.loads(json.dumps(posts["schema"]))
        change(posts["schema"])
        _write_models(project, posts=posts, tags=TAGS)

        result = run_cli(["db", "makemigrations", "unsafe"])

        assert result.exit_code == 1
        assert named in result.stderr and "--review" in result.stderr and "Code: unsafe_change" in result.stderr
        assert list((project / "migrations").glob("[0-9]*.sql")) == []

    def test_a_new_unique_index_is_refused(self, project):
        _write_models(project, posts={**POSTS, "indexes": [{"columns": ["title"]}, {"columns": ["status"], "unique": True}]},
                      tags=TAGS)

        result = run_cli(["db", "makemigrations", "unique"])

        assert result.exit_code == 1 and "posts: unique index on (status)" in result.stderr

    def test_a_rename_keeps_working(self, project):
        posts = _posts()
        posts["schema"]["state"] = {**posts["schema"].pop("status"), "renamed_from": "status"}
        _write_models(project, posts=posts, tags=TAGS)

        assert run_cli(["db", "makemigrations", "rename"]).exit_code == 0

        content = _migration(project)
        assert 'RENAME COLUMN "status" TO "state"' in _blocks(content)["postgresql"]
        assert "+ DROP:" not in content

    def test_data_steps_come_before_the_drops_and_rebuilds(self):
        old = {"posts": POSTS}
        new = {"posts": {**POSTS, "schema": {"title": POSTS["schema"]["title"],
                                             "body": {"type": "text"}}}}
        step = "UPDATE posts SET body = status;"
        for dialect in ("mysql", "postgresql"):
            statements = migration_diff._strict_statements(old, old, new, dialect, [step])
            assert statements == [statements[0], step, statements[-1]], dialect
            assert "ADD COLUMN" in statements[0] and "DROP COLUMN" in statements[-1]
        # SQLite drops status by rebuilding posts: body exists before the step, status until after it.
        statements = migration_diff._strict_statements(old, old, new, "sqlite", [step])
        assert len(statements) == 3 and statements[1] == step
        assert 'ADD COLUMN "body"' in statements[0] and 'DROP TABLE "posts";' in statements[2]

    def test_a_sqlite_rebuild_keeps_a_new_column_written_by_a_data_step(self, tmp_path):
        import sqlite3
        old = {"posts": POSTS}
        new = {"posts": {**POSTS, "schema": {"title": POSTS["schema"]["title"], "body": {"type": "text"}}}}
        statements = migration_diff._strict_statements(old, old, new, "sqlite", ["UPDATE posts SET body = status;"])
        with sqlite3.connect(tmp_path / "t.db") as conn:
            conn.executescript(generate_migration_sql(old)["sqlite"])
            conn.execute("INSERT INTO posts (id, title, status) VALUES (1, 't', 'draft')")
            conn.executescript("\n".join(statements))
            assert conn.execute("SELECT title, body FROM posts").fetchall() == [("t", "draft")]

    def test_dry_run_shows_drops_without_the_flag(self, project):
        _write_models(project, posts=POSTS)

        data = run_cli(["db", "makemigrations", "--dry-run", "--json"]).envelope["data"]

        assert data["drops"] == ["table tags"]
        assert 'DROP TABLE IF EXISTS "tags";' in data["postgresql"]
        assert "+ DROP: tags" in data["notes"]


class TestReview:
    def test_writes_commented_sql_and_marks_the_file(self, project):
        posts = _posts()
        posts["schema"]["title"] = {**posts["schema"]["title"], "type": "text"}
        del posts["schema"]["status"]
        _write_models(project, posts=posts, tags=TAGS)

        result = run_cli(["db", "makemigrations", "retype", "--review"])

        assert result.exit_code == output.EXIT_OK
        assert "commented SQL to finish" in result.stderr and migration_diff.REVIEW_LINE in result.stderr
        content = _migration(project)
        header = content.split("-- BEGIN:")[0].splitlines()
        assert f"-- {migration_diff.REVIEW_LINE}" in header and "-- + DROP: posts.status" in header
        blocks = _blocks(content)
        assert any("TYPE TEXT" in line for line in _commented_sql(blocks["postgresql"]))
        assert any("DROP COLUMN" in line for line in _commented_sql(blocks["mysql"]))

    def test_a_file_with_nothing_to_finish_is_not_marked(self, project):
        _write_models(project, posts=_posts(views={"type": "integer", "default": 0}), tags=TAGS)

        result = run_cli(["db", "makemigrations", "views", "--review"])

        assert result.exit_code == 0 and result.stderr == ""
        assert migration_diff.REVIEW_LINE not in _migration(project)

    def test_allow_data_loss_with_review_is_a_usage_error(self, project):
        result = run_cli(["db", "makemigrations", "x", "--review", "--allow-data-loss"])

        assert result.exit_code == output.EXIT_USAGE
        assert list((project / "migrations").glob("[0-9]*.sql")) == []


class TestEmpty:
    def test_writes_an_empty_block_per_dialect_and_keeps_the_snapshot(self, project):
        _write_models(project, posts=_posts(views={"type": "integer", "default": 0}), tags=TAGS)
        snapshot = (project / "migrations" / "models_snapshot.json").read_text(encoding="utf-8")

        result = run_cli(["db", "makemigrations", "backfill-slugs", "--empty"])

        assert result.exit_code == 0, result.stderr
        path = next((project / "migrations").glob("[0-9]*_backfill_slugs.sql"))
        content = path.read_text(encoding="utf-8")
        assert _blocks(content) == {dialect: "" for dialect in DIALECTS}
        assert "'-- + DROP: table.column'" in content
        assert not [line for line in content.splitlines() if line.startswith("-- + DROP:")]
        assert (project / "migrations" / "models_snapshot.json").read_text(encoding="utf-8") == snapshot
        # The model change is still waiting for its own migration.
        assert run_cli(["db", "makemigrations", "--check"]).exit_code == 1

    def test_hand_written_sql_applies(self, project):
        assert run_cli(["db", "makemigrations", "first", "--empty"]).exit_code == 0
        path = next((project / "migrations").glob("[0-9]*_first.sql"))
        path.write_text(path.read_text(encoding="utf-8").replace(
            "-- BEGIN:SQLITE\n", "-- BEGIN:SQLITE\nCREATE TABLE notes (id INTEGER PRIMARY KEY);\n"), encoding="utf-8")

        assert run_cli(["db", "migrate"]).stdout.strip() == "1 applied, 0 already applied."

    @pytest.mark.parametrize("args", [
        ["--empty"],
        ["x", "--empty", "--review"],
        ["x", "--empty", "--allow-data-loss"],
        ["x", "--empty", "--dry-run"],
    ])
    def test_bad_combinations_are_usage_errors(self, project, args):
        result = run_cli(["db", "makemigrations", *args])

        assert result.exit_code == output.EXIT_USAGE
        assert list((project / "migrations").glob("[0-9]*.sql")) == []


class TestCheck:
    def test_migrated_models_pass(self, project):
        result = run_cli(["db", "makemigrations", "--check", "--json"])

        assert result.exit_code == output.EXIT_OK
        assert result.envelope["data"] == {"migrated": True, "notes": [], "drops": [], "refused": []}
        assert run_cli(["db", "makemigrations", "--check"]).stdout.strip() == "Every model change has a migration."

    def test_a_change_without_a_migration_fails_and_writes_nothing(self, project):
        posts = _posts(views={"type": "integer", "default": 0})
        del posts["schema"]["status"]
        _write_models(project, posts=posts, tags=TAGS)
        before = sorted(p.name for p in (project / "migrations").iterdir())

        result = run_cli(["db", "makemigrations", "--check", "--json"])

        assert result.exit_code == output.EXIT_PROBLEMS
        env = result.envelope
        assert [p["code"] for p in env["problems"]] == ["models_not_migrated"]
        assert "--allow-data-loss" in env["problems"][0]["hint"]
        assert env["data"]["migrated"] is False and env["data"]["drops"] == ["column posts.status"]
        assert "+ NEW FIELD: posts.views" in env["data"]["notes"] and env["data"]["refused"] == []
        assert sorted(p.name for p in (project / "migrations").iterdir()) == before

    def test_refused_changes_name_the_field_and_what_to_do(self, project):
        posts = _posts()
        posts["schema"]["title"] = {**posts["schema"]["title"], "type": "text"}
        _write_models(project, posts=posts, tags=TAGS)

        env = run_cli(["db", "makemigrations", "--check", "--json"]).envelope

        assert env["ok"] is False
        [refused] = env["data"]["refused"]
        assert refused.startswith("posts.title: 'type' changed") and "--review" in refused
        assert not any("uncomment" in note for note in env["data"]["notes"])
        assert "refused" in env["problems"][0]["hint"]

    def test_text_output_lists_the_changes(self, project):
        _write_models(project, posts=POSTS)

        result = run_cli(["db", "makemigrations", "--check"])

        assert result.exit_code == 1
        assert "Not migrated yet:" in result.stdout and "+ DROP: tags" in result.stdout
        assert "Code: models_not_migrated" in result.stderr

    def test_a_new_project_is_not_migrated(self, project):
        (project / "migrations" / "models_snapshot.json").unlink()

        env = run_cli(["db", "makemigrations", "--check", "--json"]).envelope

        assert [p["code"] for p in env["problems"]] == ["models_not_migrated"]
        assert "+ NEW TABLE: posts" in env["data"]["notes"]

    def test_migration_files_without_a_snapshot(self, project):
        (project / "migrations" / "models_snapshot.json").unlink()
        (project / "migrations" / "20260101000000_initial.sql").write_text("", encoding="utf-8")

        env = run_cli(["db", "makemigrations", "--check", "--json"]).envelope

        assert [p["code"] for p in env["problems"]] == ["no_snapshot"]

    @pytest.mark.parametrize("args", [
        ["--check", "--dry-run"], ["--check", "--review"], ["--check", "--allow-data-loss"], ["--json"],
    ])
    def test_bad_combinations_are_usage_errors(self, project, args):
        assert run_cli(["db", "makemigrations", *args]).exit_code == output.EXIT_USAGE


class TestFirstMigration:
    """A new project's first migration needs no snapshot and no database."""

    @pytest.fixture
    def new_project(self, project):
        import shutil
        shutil.rmtree(project / "migrations")
        return project

    def test_writes_every_table_and_the_snapshot_without_a_database(self, new_project):
        result = run_cli(["db", "makemigrations"])

        assert result.exit_code == 0, result.stderr
        [path] = (new_project / "migrations").glob("[0-9]*.sql")
        assert path.name.endswith("_initial.sql")
        blocks = _blocks(path.read_text(encoding="utf-8"))
        assert 'CREATE TABLE IF NOT EXISTS "posts"' in blocks["postgresql"] and "`tags`" in blocks["mysql"]
        snapshot = json.loads((new_project / "migrations" / "models_snapshot.json").read_text(encoding="utf-8"))
        assert {"posts", "tags"} <= set(snapshot)
        assert not (new_project / "app.db").exists()
        assert run_cli(["db", "makemigrations", "--check"]).exit_code == 0

    def test_takes_the_name_given(self, new_project):
        assert run_cli(["db", "makemigrations", "schema"]).exit_code == 0
        assert [p.name.split("_", 1)[1] for p in (new_project / "migrations").glob("[0-9]*.sql")] == ["schema.sql"]

    def test_dry_run_shows_it_and_writes_nothing(self, new_project):
        data = run_cli(["db", "makemigrations", "--dry-run", "--json"]).envelope["data"]

        assert data["changes"] is True and data["drops"] == []
        assert any('CREATE TABLE IF NOT EXISTS "tags"' in s for s in data["sqlite"])
        assert not (new_project / "migrations").exists()

    def test_then_migrate_creates_the_tables(self, new_project):
        import sqlite3
        assert run_cli(["db", "makemigrations"]).exit_code == 0

        assert run_cli(["db", "migrate"]).stdout.strip() == "1 applied, 0 already applied."
        with sqlite3.connect(new_project / "app.db") as conn:
            tables = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"posts", "tags", "kirak_migrations"} <= tables

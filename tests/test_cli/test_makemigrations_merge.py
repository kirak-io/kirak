# SPDX-License-Identifier: Apache-2.0
"""`kirak db makemigrations --merge`: models_snapshot.json merged as data from git's base, ours and
theirs, or from three files as a git merge driver."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from kirak.cli import migration_diff
from kirak.cli.snapshot_merge import merge_snapshots, snapshot_text
from tests.test_cli.leak_harness import run_cli

ROOT = Path(__file__).resolve().parents[2]
SNAPSHOT = "migrations/models_snapshot.json"
TITLE = {"type": "string", "max_length": 100}
POSTS = {"table": "posts", "schema": {"title": TITLE}, "indexes": [{"columns": ["title"]}]}
TAGS = {"table": "tags", "schema": {"name": {"type": "string"}}, "indexes": [{"columns": ["name"]}]}

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


@pytest.fixture(autouse=True)
def restore_environ():
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


def _posts(**changes):
    return {**POSTS, **changes}


def _with_fields(**fields):
    return _posts(schema={**POSTS["schema"], **fields})


def _where(conflicts):
    return [conflict.where for conflict in conflicts]


class TestMerge:
    def test_fields_added_on_each_side_are_both_kept(self):
        ours = {"posts": _with_fields(body={"type": "text"})}
        theirs = {"posts": _with_fields(views={"type": "integer", "default": 0})}
        merged, conflicts = merge_snapshots({"posts": POSTS}, ours, theirs)
        assert conflicts == []
        assert merged["posts"]["schema"] == {"title": TITLE, "body": {"type": "text"},
                                             "views": {"type": "integer", "default": 0}}

    def test_a_change_on_one_side_is_taken(self):
        ours = {"posts": _with_fields(title={**TITLE, "max_length": 200})}
        theirs = {"posts": _with_fields(body={"type": "text"})}
        merged, conflicts = merge_snapshots({"posts": POSTS}, ours, theirs)
        assert conflicts == []
        assert merged["posts"]["schema"] == {"title": {**TITLE, "max_length": 200}, "body": {"type": "text"}}

    def test_the_same_change_on_both_sides_is_taken_once(self):
        side = {"posts": _with_fields(body={"type": "text"}), "tags": TAGS}
        merged, conflicts = merge_snapshots({"posts": POSTS}, side, json.loads(json.dumps(side)))
        assert (merged, conflicts) == (side, [])

    def test_a_field_changed_differently_on_both_sides_is_a_conflict_naming_it(self):
        ours = {"posts": _with_fields(title={**TITLE, "max_length": 200})}
        theirs = {"posts": _with_fields(title={**TITLE, "max_length": 50})}
        _, conflicts = merge_snapshots({"posts": POSTS}, ours, theirs)
        assert _where(conflicts) == ["posts.schema.title"]
        assert '"max_length": 200' in conflicts[0].ours and '"max_length": 50' in conflicts[0].theirs

    def test_a_field_removed_on_one_side_and_changed_on_the_other_is_a_conflict(self):
        ours = {"posts": _posts(schema={})}
        theirs = {"posts": _with_fields(title={**TITLE, "required": True})}
        _, conflicts = merge_snapshots({"posts": POSTS}, ours, theirs)
        assert _where(conflicts) == ["posts.schema.title"]
        assert conflicts[0].ours == "removed it"

    def test_every_conflict_is_reported(self):
        ours = {"posts": _posts(schema={"title": {**TITLE, "max_length": 1}}, soft_delete=True),
                "tags": {**TAGS, "table": "labels"}}
        theirs = {"posts": _posts(schema={"title": {**TITLE, "max_length": 2}}, soft_delete=False),
                  "tags": {**TAGS, "table": "topics"}}
        _, conflicts = merge_snapshots({"posts": POSTS, "tags": TAGS}, ours, theirs)
        assert _where(conflicts) == ["posts.schema.title", "posts.soft_delete", "tags.table"]

    def test_indexes_are_matched_by_their_columns(self):
        ours = {"posts": _posts(indexes=[{"columns": ["title"]}, {"columns": ["title", "id"]}])}
        theirs = {"posts": _posts(indexes=[{"columns": ["title"], "unique": True}])}
        merged, conflicts = merge_snapshots({"posts": POSTS}, ours, theirs)
        assert conflicts == []
        assert merged["posts"]["indexes"] == [{"columns": ["title"], "unique": True}, {"columns": ["title", "id"]}]

    def test_one_index_changed_differently_is_a_conflict_naming_its_columns(self):
        ours = {"posts": _posts(indexes=[{"columns": ["title"], "unique": True}])}
        theirs = {"posts": _posts(indexes=[])}
        _, conflicts = merge_snapshots({"posts": POSTS}, ours, theirs)
        assert _where(conflicts) == ["posts.indexes(title)"]

    def test_another_key_is_one_value(self):
        ours = {"posts": _posts(access={"fetch": [{"role": "user"}]})}
        theirs = {"posts": _posts(access={"fetch": [{"role": "admin"}]})}
        _, conflicts = merge_snapshots({"posts": POSTS}, ours, theirs)
        assert _where(conflicts) == ["posts.access"]

    def test_models_added_and_removed_on_either_side(self):
        base = {"posts": POSTS, "tags": TAGS}
        ours = {"posts": POSTS, "authors": {"table": "authors", "schema": {}}}
        theirs = {"posts": POSTS, "tags": TAGS, "notes": {"table": "notes", "schema": {}}}
        merged, conflicts = merge_snapshots(base, ours, theirs)
        assert conflicts == []
        assert sorted(merged) == ["authors", "notes", "posts"]

    def test_a_model_removed_on_one_side_and_changed_on_the_other_is_a_conflict(self):
        _, conflicts = merge_snapshots({"posts": POSTS}, {}, {"posts": _with_fields(body={"type": "text"})})
        assert [(c.where, c.ours, c.theirs) for c in conflicts] == [("posts", "removed it", "changed it")]

    def test_no_base_merges_two_first_migrations(self):
        ours = {"posts": _with_fields(body={"type": "string"}), "tags": TAGS}
        theirs = {"posts": _with_fields(body={"type": "text"}, views={"type": "integer"})}
        merged, conflicts = merge_snapshots({}, ours, theirs)
        assert merged["tags"] == TAGS
        assert merged["posts"]["schema"]["views"] == {"type": "integer"}
        assert _where(conflicts) == ["posts.schema.body"]

    def test_the_snapshot_text_is_sorted_with_a_final_newline(self):
        text = snapshot_text({"tags": TAGS, "posts": _with_fields(body={"type": "text"})})
        assert text == json.dumps(json.loads(text), indent=2, sort_keys=True) + "\n"
        assert text.index('"posts"') < text.index('"tags"')


def _write(path, models):
    path.write_text(json.dumps(models), encoding="utf-8")


class TestFiles:
    @pytest.fixture
    def versions(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _write(tmp_path / "base.json", {"posts": POSTS})
        _write(tmp_path / "ours.json", {"posts": _with_fields(body={"type": "text"})})
        _write(tmp_path / "theirs.json", {"posts": POSTS, "tags": TAGS})
        return tmp_path

    def test_three_files_merge_into_ours_without_a_project(self, versions):
        result = run_cli(["db", "makemigrations", "--merge", "base.json", "ours.json", "theirs.json"])
        assert result.exit_code == 0, result.stdout + result.stderr
        text = (versions / "ours.json").read_text(encoding="utf-8")
        assert json.loads(text) == {"posts": _with_fields(body={"type": "text"}), "tags": TAGS}
        assert text == snapshot_text(json.loads(text))

    def test_json_names_the_file_written(self, versions):
        result = run_cli(["db", "makemigrations", "--merge", "base.json", "ours.json", "theirs.json", "--json"])
        assert result.exit_code == 0
        assert result.envelope["data"] == {"written": str(versions / "ours.json"), "from_git": False}

    def test_a_conflict_writes_nothing_and_exits_1(self, versions):
        _write(versions / "theirs.json", {"posts": _with_fields(body={"type": "string"})})
        before = (versions / "ours.json").read_text(encoding="utf-8")
        result = run_cli(["db", "makemigrations", "--merge", "base.json", "ours.json", "theirs.json", "--json"])
        assert result.exit_code == 1
        problem, = result.envelope["problems"]
        assert (problem["code"], problem["path"]) == ("snapshot_conflict", "posts.schema.body")
        assert (versions / "ours.json").read_text(encoding="utf-8") == before

    def test_an_empty_base_is_no_base(self, versions):
        (versions / "base.json").write_text("", encoding="utf-8")
        result = run_cli(["db", "makemigrations", "--merge", "base.json", "ours.json", "theirs.json"])
        assert result.exit_code == 0, result.stderr

    def test_a_version_that_is_not_json_is_a_problem(self, versions):
        (versions / "theirs.json").write_text("<<<<<<< HEAD", encoding="utf-8")
        result = run_cli(["db", "makemigrations", "--merge", "base.json", "ours.json", "theirs.json", "--json"])
        assert result.exit_code == 1
        assert result.envelope["problems"][0]["code"] == "invalid_json"

    def test_a_missing_file_is_a_usage_error(self, versions):
        result = run_cli(["db", "makemigrations", "--merge", "base.json", "ours.json", "nope.json", "--json"])
        assert result.exit_code == 2
        assert result.envelope["problems"][0]["code"] == "bad_argument"

    @pytest.mark.parametrize("args", [
        ["--merge", "--dry-run"], ["--merge", "--check"], ["--merge", "x", "--empty"], ["--merge", "--review"],
        ["--merge", "--allow-data-loss"], ["--merge", "a", "b"], ["one", "two"],
    ])
    def test_bad_combinations_are_usage_errors(self, versions, args):
        assert run_cli(["db", "makemigrations", *args]).exit_code == 2


def _git(root, *args):
    result = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=60,
                            env={**os.environ, "PYTHONPATH": str(ROOT)})
    return result


def _ok(root, *args):
    result = _git(root, *args)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def _models(project, **fields):
    (project / "models" / "posts.json").write_text(json.dumps(_with_fields(**fields)), encoding="utf-8")


def _makemigrations(project, monkeypatch, name):
    monkeypatch.chdir(project)
    result = run_cli(["db", "makemigrations", name])
    assert result.exit_code == 0, result.stdout + result.stderr


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repository whose project, in a subfolder, has its first migration committed on main and two
    branches that each add a field to posts. The fields sort next to each other in the snapshot, so
    git's line merge conflicts."""
    root = tmp_path / "repo"
    project = root / "app"
    (project / "models").mkdir(parents=True)
    (project / "kirak.json").write_text(json.dumps({"database": {"type": "sqlite", "name": "app.db"}}),
                                        encoding="utf-8")
    _models(project)
    _ok(root, "init", "-q", "-b", "main")
    _ok(root, "config", "user.name", "Test User")
    _ok(root, "config", "user.email", "test@example.com")
    _ok(root, "config", "core.autocrlf", "false")
    _makemigrations(project, monkeypatch, "initial")
    _ok(root, "add", ".")
    _ok(root, "commit", "-q", "-m", "initial")
    for branch, field in (("ours", "subtitle"), ("theirs", "summary")):
        _ok(root, "checkout", "-q", "-b", branch, "main")
        _models(project, **{field: {"type": "string"}})
        _makemigrations(project, monkeypatch, f"add_{field}")
        _ok(root, "add", ".")
        _ok(root, "commit", "-q", "-m", f"add {field}")
    _ok(root, "checkout", "-q", "ours")
    return root


def _snapshot(project):
    return json.loads((project / SNAPSHOT).read_text(encoding="utf-8"))


@needs_git
class TestGit:
    def test_a_conflicted_snapshot_is_merged_and_check_passes(self, repo, monkeypatch):
        project = repo / "app"
        assert _git(repo, "merge", "-q", "theirs").returncode != 0
        assert f"app/{SNAPSHOT}" in _ok(repo, "diff", "--name-only", "--diff-filter=U")
        # The models conflict too: the person resolves them, the snapshot is merged as data.
        _models(project, subtitle={"type": "string"}, summary={"type": "string"})
        monkeypatch.chdir(project / "models")

        result = run_cli(["db", "makemigrations", "--merge"])

        assert result.exit_code == 0, result.stdout + result.stderr
        assert f"git add {SNAPSHOT}" in result.stdout
        assert set(_snapshot(project)["posts"]["schema"]) == {"title", "subtitle", "summary"}
        check = run_cli(["db", "makemigrations", "--check"])
        assert check.exit_code == 0, check.stdout + check.stderr

    def test_no_conflict_in_progress_is_a_problem(self, repo, monkeypatch):
        monkeypatch.chdir(repo / "app")
        result = run_cli(["db", "makemigrations", "--merge", "--json"])
        assert result.exit_code == 1
        problem, = result.envelope["problems"]
        assert problem["code"] == "command_failed"
        assert "not in a git conflict" in problem["message"]

    def test_outside_a_repository_is_a_problem(self, tmp_path, monkeypatch):
        project = tmp_path / "solo"
        project.mkdir()
        (project / "kirak.json").write_text("{}", encoding="utf-8")
        monkeypatch.chdir(project)
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
        result = run_cli(["db", "makemigrations", "--merge", "--json"])
        assert result.exit_code == 1
        assert result.envelope["problems"][0]["code"] == "command_failed"

    def _register_driver(self, repo):
        (repo / ".gitattributes").write_text(f"app/{SNAPSHOT} merge=kirak-snapshot\n", encoding="utf-8")
        _ok(repo, "add", ".gitattributes")
        _ok(repo, "commit", "-q", "-m", "attributes")
        python = Path(sys.executable).as_posix()
        _ok(repo, "config", "merge.kirak-snapshot.driver", f'"{python}" -m kirak db makemigrations --merge %O %A %B')

    def test_as_a_merge_driver_git_merges_the_snapshot_itself(self, repo):
        self._register_driver(repo)
        _git(repo, "merge", "-q", "theirs")
        conflicted = _ok(repo, "diff", "--name-only", "--diff-filter=U").split()
        assert conflicted == ["app/models/posts.json"]
        assert set(_snapshot(repo / "app")["posts"]["schema"]) == {"title", "subtitle", "summary"}

    def test_as_a_merge_driver_a_conflict_leaves_the_snapshot_conflicted(self, repo, monkeypatch):
        self._register_driver(repo)
        project = repo / "app"
        _ok(repo, "checkout", "-q", "theirs")
        snapshot = _snapshot(project)
        snapshot["posts"]["schema"]["subtitle"] = {"type": "text"}
        (project / SNAPSHOT).write_text(snapshot_text(snapshot), encoding="utf-8")
        _ok(repo, "commit", "-q", "-am", "subtitle as text")
        _ok(repo, "checkout", "-q", "ours")

        _git(repo, "merge", "-q", "theirs")

        assert f"app/{SNAPSHOT}" in _ok(repo, "diff", "--name-only", "--diff-filter=U").split()
        assert _snapshot(project)["posts"]["schema"]["subtitle"] == {"type": "string"}


def test_the_snapshot_order_does_not_decide_the_column_order(tmp_path, monkeypatch):
    """The snapshot is written sorted; new columns are still added in the models' order."""
    project = tmp_path / "proj"
    (project / "models").mkdir(parents=True)
    (project / "kirak.json").write_text(json.dumps({"database": {"type": "sqlite", "name": "app.db"}}),
                                        encoding="utf-8")
    _models(project)
    _makemigrations(project, monkeypatch, "initial")
    assert (project / SNAPSHOT).read_text(encoding="utf-8") == snapshot_text(_snapshot(project))
    _models(project, zeta={"type": "string"}, alpha={"type": "string"})

    diff = migration_diff._diff(root=project)

    adds = [statement for statement in diff["sqlite"] if "ADD COLUMN" in statement]
    assert [statement.split('"')[3] for statement in adds] == ["zeta", "alpha"]

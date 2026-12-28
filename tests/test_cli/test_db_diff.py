# SPDX-License-Identifier: Apache-2.0
"""`kirak db diff --against DIR`: what would change, and which changes drop data."""

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from kirak.cli import output
from kirak.cli.diff import compute_diff, destructive_changes
from tests.test_cli.leak_harness import run_cli


def _model(table: str, **fields: str) -> Dict[str, Any]:
    return {"table": table, "schema": {name: {"type": kind} for name, kind in fields.items()}}


def _write_project(root: Path, models: Dict[str, Dict[str, Any]], modules: Optional[List[str]] = None) -> Path:
    (root / "models").mkdir(parents=True)
    for name, model in models.items():
        (root / "models" / f"{name}.json").write_text(json.dumps(model), encoding="utf-8")
    (root / "kirak.json").write_text(json.dumps({"modules": modules or []}), encoding="utf-8")
    return root


OLD = {"posts": _model("posts", title="string", body="text")}


class TestDestructiveChanges:
    def test_a_removed_field_is_a_dropped_column(self):
        new = {"posts": _model("posts", title="string")}
        assert destructive_changes(OLD, new) == [
            {"type": "drop_column", "model": "posts", "table": "posts", "field": "body"}
        ]

    def test_a_removed_model_is_a_dropped_table(self):
        assert destructive_changes(OLD, {}) == [{"type": "drop_table", "model": "posts", "table": "posts"}]

    def test_a_renamed_field_drops_the_old_column(self):
        new = {"posts": _model("posts", title="string", content="text")}
        assert destructive_changes(OLD, new) == [
            {"type": "drop_column", "model": "posts", "table": "posts", "field": "body"}
        ]

    def test_a_model_that_points_at_another_table_leaves_the_old_table_behind(self):
        new = {"posts": _model("articles", title="string", body="text")}
        assert destructive_changes(OLD, new) == [{"type": "drop_table", "model": "posts", "table": "posts"}]

    def test_the_table_defaults_to_the_model_name(self):
        old = {"posts": {"schema": {"title": {"type": "string"}}}}
        assert destructive_changes(old, {}) == [{"type": "drop_table", "model": "posts", "table": "posts"}]

    @pytest.mark.parametrize("new", [
        {"posts": _model("posts", title="string", body="text", slug="string")},
        {"posts": _model("posts", title="integer", body="text")},
        {**OLD, "tags": _model("tags", name="string")},
        OLD,
    ])
    def test_adding_or_changing_is_not_destructive(self, new):
        assert destructive_changes(OLD, new) == []

    def test_implicit_columns_are_not_reported(self):
        old = {"posts": {"table": "posts", "schema": {"id": {"type": "integer"}, "title": {"type": "string"}}}}
        new = {"posts": _model("posts", title="string")}
        assert destructive_changes(old, new) == []

    def test_every_change_is_also_written_as_commented_destructive_sql(self):
        new = {"posts": _model("posts", title="string"), "tags": _model("tags", name="string")}
        old = {**OLD, "authors": _model("authors", name="string")}
        stmts, _ = compute_diff(old, new, "mysql")
        commented = [s for s in stmts if "DESTRUCTIVE" in s]
        assert len(commented) == len(destructive_changes(old, new)) == 2


class TestDiffCommand:
    @pytest.fixture
    def run(self, tmp_path, monkeypatch):
        def go(old_models, new_models, old_modules=None, new_modules=None, *extra):
            old = _write_project(tmp_path / "old", old_models, old_modules)
            new = _write_project(tmp_path / "new", new_models, new_modules)
            monkeypatch.chdir(new)
            return run_cli(["db", "diff", "--against", str(old), "--json", *extra])
        return go

    def test_a_dropped_column_is_reported(self, run):
        result = run(OLD, {"posts": _model("posts", title="string")})
        assert result.exit_code == output.EXIT_OK
        env = result.envelope
        assert (env["command"], env["ok"], env["problems"]) == ("db diff", True, [])
        assert env["data"]["changes"] is True
        assert env["data"]["destructive"] == [
            {"type": "drop_column", "model": "posts", "table": "posts", "field": "body"}
        ]
        assert any("posts.body" in note for note in env["data"]["notes"])

    def test_no_changes(self, run):
        result = run(OLD, OLD)
        assert result.envelope["data"] == {"changes": False, "destructive": [], "notes": []}

    def test_an_added_field_changes_nothing_destructive(self, run):
        result = run(OLD, {"posts": _model("posts", title="string", body="text", slug="string")})
        assert result.envelope["data"]["changes"] is True
        assert result.envelope["data"]["destructive"] == []

    def test_turning_a_module_off_drops_its_tables(self, run):
        result = run(OLD, OLD, old_modules=["payments"], new_modules=[])
        destructive = result.envelope["data"]["destructive"]
        assert destructive and all(c["type"] == "drop_table" for c in destructive)
        assert "posts" not in {c["model"] for c in destructive}

    def test_text_output_lists_the_destructive_changes(self, tmp_path, monkeypatch):
        old = _write_project(tmp_path / "old", OLD)
        new = _write_project(tmp_path / "new", {"posts": _model("posts", title="string")})
        monkeypatch.chdir(new)
        result = run_cli(["db", "diff", "--against", str(old)])
        assert result.exit_code == output.EXIT_OK
        assert "Destructive changes" in result.stdout
        assert "DROP COLUMN posts.body" in result.stdout

    def test_text_output_with_no_changes(self, tmp_path, monkeypatch):
        old = _write_project(tmp_path / "old", OLD)
        new = _write_project(tmp_path / "new", OLD)
        monkeypatch.chdir(new)
        assert "No changes detected." in run_cli(["db", "diff", "--against", str(old)]).stdout

    def test_the_before_side_must_be_a_project(self, tmp_path, monkeypatch):
        new = _write_project(tmp_path / "new", OLD)
        (tmp_path / "empty").mkdir()
        monkeypatch.chdir(new)
        result = run_cli(["db", "diff", "--against", str(tmp_path / "empty"), "--json"])
        assert result.exit_code == output.EXIT_USAGE

    def test_the_before_side_needs_its_own_kirak_json(self, tmp_path, monkeypatch):
        """A folder without kirak.json inside a project was compared against that project
        (the lookup walked up), so a wrong path reported no changes instead of an error."""
        new = _write_project(tmp_path / "new", OLD)
        (new / "snapshot").mkdir()
        monkeypatch.chdir(new)
        result = run_cli(["db", "diff", "--against", str(new / "snapshot"), "--json"])
        assert result.exit_code == output.EXIT_USAGE
        assert result.envelope["problems"][0]["code"] == "not_a_project"

    def test_against_is_required(self, tmp_path, monkeypatch):
        monkeypatch.chdir(_write_project(tmp_path / "new", OLD))
        assert run_cli(["db", "diff", "--json"]).exit_code == output.EXIT_USAGE

    def test_nothing_is_written(self, tmp_path, monkeypatch):
        old = _write_project(tmp_path / "old", OLD)
        new = _write_project(tmp_path / "new", {"posts": _model("posts", title="string")})
        monkeypatch.chdir(new)

        def files(root):
            return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())

        before = (files(old), files(new))
        run_cli(["db", "diff", "--against", str(old), "--json"])
        assert (files(old), files(new)) == before

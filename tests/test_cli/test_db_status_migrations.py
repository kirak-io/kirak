# SPDX-License-Identifier: Apache-2.0
"""kirak db status names the model changes no migration covers, which kirak deploy refuses."""
import json

import pytest

from tests.test_cli.leak_harness import run_cli

TITLE = {"title": {"type": "string", "max_length": 100}}
HINT = "Run `kirak db makemigrations`."


def _project(tmp_path, monkeypatch):
    root = tmp_path / "blog"
    (root / "models").mkdir(parents=True)
    (root / "kirak.json").write_text('{"database": {"type": "sqlite", "name": "app.db"}}', encoding="utf-8")
    _write_posts(root, TITLE)
    monkeypatch.chdir(root)
    return root


def _write_posts(root, fields):
    (root / "models" / "posts.json").write_text(json.dumps(
        {"table": "posts", "schema": fields, "indexes": [{"columns": ["title"]}]}), encoding="utf-8")


def _codes(envelope):
    return [(p["severity"], p["code"]) for p in envelope["problems"]]


def test_db_status_warns_of_a_model_change_without_a_migration(tmp_path, monkeypatch):
    root = _project(tmp_path, monkeypatch)
    assert run_cli(["db", "makemigrations"]).exit_code == 0
    _write_posts(root, {**TITLE, "views": {"type": "integer"}})

    as_json = run_cli(["db", "status", "--json"])
    as_text = run_cli(["db", "status"])

    assert as_json.exit_code == 0, as_json.output
    [problem] = [p for p in as_json.envelope["problems"] if p["code"] == "models_not_migrated"]
    assert (problem["severity"], problem["hint"]) == ("warning", HINT)
    assert as_text.exit_code == 0, as_text.output
    assert "The models have changes no migration covers yet." in as_text.stderr and HINT in as_text.stderr


def test_db_status_says_nothing_of_migrations_once_they_cover_the_models(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch)
    assert run_cli(["db", "makemigrations"]).exit_code == 0

    result = run_cli(["db", "status", "--json"])

    assert "models_not_migrated" not in [code for _, code in _codes(result.envelope)]
    assert "The models have changes" not in run_cli(["db", "status"]).stderr


def _conflict_the_snapshot(root):
    snapshot = root / "migrations" / "models_snapshot.json"
    snapshot.write_text("<<<<<<< HEAD\n" + snapshot.read_text(encoding="utf-8"), encoding="utf-8")


def _break_a_model(root):
    (root / "models" / "posts.json").write_text("{bad", encoding="utf-8")


@pytest.mark.parametrize("break_it, reason, next_command", [
    (_conflict_the_snapshot, "unresolved git merge conflict", "kirak db makemigrations --merge"),
    (_break_a_model, "Expecting property name", "kirak validate"),
])
def test_db_status_still_lists_the_migrations_when_the_models_cannot_be_checked(
        tmp_path, monkeypatch, break_it, reason, next_command):
    root = _project(tmp_path, monkeypatch)
    assert run_cli(["db", "makemigrations"]).exit_code == 0
    break_it(root)

    as_json = run_cli(["db", "status", "--json"])
    as_text = run_cli(["db", "status"])

    assert as_json.exit_code == 0, as_json.output
    assert [m["status"] for m in as_json.envelope["data"]["migrations"]] == ["pending"]
    [problem] = [p for p in as_json.envelope["problems"] if p["code"] == "migrations_not_checked"]
    assert problem["severity"] == "warning" and reason in problem["message"]
    assert problem["next"] == next_command
    assert as_text.exit_code == 0, as_text.output
    assert "_initial" in as_text.stdout and next_command in as_text.stderr


def test_db_status_marks_a_pending_file_older_than_the_newest_applied_one(tmp_path, monkeypatch):
    root = _project(tmp_path, monkeypatch)
    assert run_cli(["db", "makemigrations"]).exit_code == 0
    assert run_cli(["db", "migrate"]).exit_code == 0
    (root / "migrations" / "20200101000000_old.sql").write_text("CREATE TABLE old (id INTEGER);", encoding="utf-8")

    data = run_cli(["db", "status", "--json"]).envelope["data"]

    assert [(row["status"], row.get("out_of_order")) for row in data["migrations"]] == [
        ("pending", True), ("applied", None)]
    assert data["pending"] == 1
    assert "pending (OUT OF ORDER)" in run_cli(["db", "status"]).stdout

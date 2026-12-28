# SPDX-License-Identifier: Apache-2.0
"""kirak validate warns of the model changes no migration covers, which kirak deploy refuses."""
import json

import pytest

from kirak.cli.commands.validate import validate_facts
from kirak.cli.deploy import engine
from tests.test_cli.leak_harness import run_cli

TITLE = {"title": {"type": "string", "max_length": 100}}
VIEWS = {**TITLE, "views": {"type": "integer"}}
MIGRATION_CODES = {"models_not_migrated", "migrations_not_checked", "no_snapshot"}


def _write_posts(root, fields):
    (root / "models" / "posts.json").write_text(json.dumps(
        {"table": "posts", "schema": fields, "indexes": [{"columns": ["title"]}]}), encoding="utf-8")


@pytest.fixture
def migrated(tmp_path, monkeypatch):
    """A project whose migrations cover its models."""
    root = tmp_path / "blog"
    (root / "models").mkdir(parents=True)
    (root / "kirak.json").write_text('{"database": {"type": "sqlite", "name": "app.db"}}', encoding="utf-8")
    _write_posts(root, VIEWS)
    monkeypatch.chdir(root)
    assert run_cli(["db", "makemigrations"]).exit_code == 0
    return root


@pytest.fixture
def unmigrated(migrated):
    _write_posts(migrated, {**VIEWS, "likes": {"type": "integer"}})
    return migrated


def _conflict_the_snapshot(root):
    snapshot = root / "migrations" / "models_snapshot.json"
    snapshot.write_text("<<<<<<< HEAD\n" + snapshot.read_text(encoding="utf-8"), encoding="utf-8")


def _reported(*args):
    envelope = run_cli(["validate", *args, "--json"]).envelope
    return [p for p in envelope["problems"] if p["code"] in MIGRATION_CODES]


@pytest.mark.parametrize("kind", [[], ["models"], ["models,agents"]])
def test_a_model_change_without_a_migration_is_a_warning(unmigrated, kind):
    result = run_cli(["validate", *kind, "--json"])

    assert result.exit_code == 0 and result.envelope["ok"] is True
    [problem] = [p for p in result.envelope["problems"] if p["code"] == "models_not_migrated"]
    assert (problem["severity"], problem["hint"]) == ("warning", "Run `kirak db makemigrations`.")
    data = result.envelope["data"]
    assert (data["valid"], data["errors"], data["warnings"]) == (True, 0, len(result.envelope["problems"]))


def test_the_warning_in_text(unmigrated):
    result = run_cli(["validate", "models"])

    assert result.exit_code == 0
    assert result.stdout == "ok     Valid, with 1 warning.\n"
    assert "warn   The models have changes no migration covers yet." in result.stderr
    assert "Run `kirak db makemigrations`." in result.stderr


@pytest.mark.parametrize("fields, hint", [
    (TITLE, "Run `kirak db makemigrations --allow-data-loss`: the migration drops tables or columns."),
    ({**VIEWS, "views": {"type": "string"}}, "Fix the refused changes, then run `kirak db makemigrations`."),
])
def test_the_hint_fits_drops_and_refused_changes(migrated, fields, hint):
    _write_posts(migrated, fields)
    [problem] = _reported()
    assert (problem["code"], problem["hint"]) == ("models_not_migrated", hint)


def test_nothing_is_said_once_migrations_cover_the_models(migrated):
    assert _reported() == []


def test_migration_files_without_their_snapshot_are_a_warning(migrated):
    (migrated / "migrations" / "models_snapshot.json").unlink()
    [problem] = _reported()
    assert (problem["code"], problem["severity"]) == ("no_snapshot", "warning")


def test_a_check_that_cannot_run_is_a_warning(unmigrated):
    _conflict_the_snapshot(unmigrated)
    as_json = run_cli(["validate", "models", "--json"])
    as_text = run_cli(["validate", "models"])

    assert as_json.exit_code == as_text.exit_code == 0
    assert as_json.envelope["data"]["valid"] is True
    [problem] = as_json.envelope["problems"]
    assert (problem["code"], problem["severity"]) == ("migrations_not_checked", "warning")
    assert "unresolved git merge conflict" in problem["message"]
    assert problem["next"] == "kirak db makemigrations --merge"
    assert "unresolved git merge conflict" in as_text.stderr and problem["next"] in as_text.stderr


def test_a_check_that_cannot_run_never_sends_back_to_kirak_validate(unmigrated):
    (unmigrated / "migrations" / "models_snapshot.json").write_text("[]", encoding="utf-8")
    [problem] = _reported()
    assert problem["code"] == "migrations_not_checked" and "next" not in problem


@pytest.mark.parametrize("kind", ["manifest", "agents", "mcp", "integrations", "manifest,agents"])
def test_kinds_without_models_skip_the_check(unmigrated, kind):
    assert _reported(kind) == []


def test_a_draft_skips_the_check(unmigrated):
    posts = str(unmigrated / "models" / "posts.json")
    assert _reported("models", "--file", posts) == []
    assert _reported("--override", f"model:posts={posts}") == []
    assert _reported("--override", f"manifest={unmigrated / 'kirak.json'}") == []


@pytest.mark.parametrize("file, text", [
    ("models/posts.json", '{"table": "posts", "schema": {"title": {"type": "bogus"}}}'),
    ("models/posts.json", "{bad"),
    ("kirak.json", '{"database": {"type": "sqlite", "name": "app.db"}, "bogus": 1}'),
])
def test_errors_in_the_models_or_kirak_json_skip_the_check(unmigrated, file, text):
    (unmigrated / file).write_text(text, encoding="utf-8")
    result = run_cli(["validate", "--json"])
    assert result.exit_code == 1
    assert MIGRATION_CODES.isdisjoint(p["code"] for p in result.envelope["problems"])


def test_an_error_in_an_agent_file_does_not_skip_the_check(unmigrated):
    (unmigrated / "agents").mkdir()
    (unmigrated / "agents" / "helper.json").write_text("{bad", encoding="utf-8")
    assert run_cli(["validate", "--json"]).exit_code == 1
    assert [p["code"] for p in _reported()] == ["models_not_migrated"]


def test_the_check_reads_the_project_named_by_dir(unmigrated, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert [p["code"] for p in _reported("--dir", str(unmigrated))] == ["models_not_migrated"]


@pytest.mark.parametrize("break_it, code", [
    (lambda root: None, "models_not_migrated"),
    (_conflict_the_snapshot, "migrations_not_checked"),
])
async def test_the_mcp_tool_reports_what_the_command_reports(unmigrated, break_it, code):
    pytest.importorskip("mcp")
    from kirak.cli.mcp_dev.server import build_server

    break_it(unmigrated)
    server = build_server()

    async def problems(**arguments):
        answer = await server.call_tool("kirak_validate", {"directory": str(unmigrated), **arguments})
        return json.loads(answer.content[0].text)

    answer = await problems()
    assert answer["ok"] is True and answer["data"]["valid"] is True
    assert [p for p in answer["problems"] if p["code"] in MIGRATION_CODES] == _reported()
    assert [p["code"] for p in _reported()] == [code]
    draft = json.loads((unmigrated / "models" / "posts.json").read_text(encoding="utf-8"))
    for skipped in ({"kind": "manifest"}, {"drafts": {"model:posts": draft}}):
        assert MIGRATION_CODES.isdisjoint(p["code"] for p in (await problems(**skipped))["problems"])


async def test_deploy_reports_the_problem_once_as_an_error(unmigrated, monkeypatch, capfd):
    monkeypatch.setenv("KIRAK_SKIP_VERSION_CHECK", "1")
    (unmigrated / "models.json").write_text("{}", encoding="utf-8")

    problems = await engine.run_preflight(unmigrated, None)

    assert [p.severity for p in problems if p.code == "models_not_migrated"] == ["error"]
    # The models are read once for the check, so what it says of them is printed once
    assert capfd.readouterr().err.count("ignored models.json") == 1


async def test_a_check_that_cannot_run_still_stops_the_deploy(unmigrated, monkeypatch):
    from kirak.core.problems import CommandError

    monkeypatch.setenv("KIRAK_SKIP_VERSION_CHECK", "1")
    _conflict_the_snapshot(unmigrated)
    with pytest.raises(CommandError) as stopped:
        await engine.run_preflight(unmigrated, None)
    assert stopped.value.code == "snapshot_unmerged"


def test_validate_facts_can_leave_the_check_to_its_caller(unmigrated):
    _data, problems = validate_facts(directory=str(unmigrated), migrations=False)
    assert MIGRATION_CODES.isdisjoint(p.code for p in problems)

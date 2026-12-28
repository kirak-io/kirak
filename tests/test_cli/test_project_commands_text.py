# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Text output of the project commands (info, env, modules, providers, catalog, validate, fmt,
schema, new, run): the shared labels, tables that wrap only on a terminal, and no colour off
one. Their --json envelopes are covered by each command's own tests."""
import io
import json

import pytest
import uvicorn
from rich.console import Console

from kirak.cli import output
from kirak.cli.commands import catalog as catalog_command
from kirak.cli.commands import env as env_command
from kirak.cli.commands.validate import problems_by_file
from kirak.core.problems import error, warning
from tests.test_cli.leak_harness import run_cli

DIM = "\x1b[2m"
GREEN = "\x1b[32m"
RED = "\x1b[31m"


@pytest.fixture(autouse=True)
def _plain_env(monkeypatch):
    for name in ("NO_COLOR", "FORCE_COLOR", "COLUMNS", "TTY_COMPATIBLE", "TTY_INTERACTIVE", "PORT"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "shop"
    (root / "models").mkdir(parents=True)
    (root / "kirak.json").write_text(json.dumps({"database": {"type": "sqlite", "name": "shop.db"}}),
                                     encoding="utf-8")
    for table in ("posts", "tags"):
        (root / "models" / f"{table}.json").write_text(
            json.dumps({"table": table, "schema": {"title": {"type": "string"}},
                        "indexes": [{"columns": ["title"]}]}), encoding="utf-8")
    (root / "migrations").mkdir()
    (root / "migrations" / "0001_initial.sql").write_text("-- sql\n", encoding="utf-8")
    monkeypatch.chdir(root)
    return root


def _laid_out(renderable, width: int) -> str:
    console = Console(file=io.StringIO(), width=width, color_system=None)
    console.print(renderable, crop=False)
    return console.file.getvalue()


# ---------------------------------------------------------------------------
# kirak info
# ---------------------------------------------------------------------------

def test_info_is_a_key_value_block_with_model_names_and_plurals(project):
    out = run_cli(["info"]).stdout
    assert "Models:     2 models in models/: posts, tags" in out
    assert "Migrations: 1 file, no snapshot" in out
    assert "file(s)" not in out and "Model names" not in out
    assert "\x1b[" not in out


def test_info_merges_stale_schemas_into_one_line(project):
    run_cli(["schema"])
    for name in ("agent", "model"):
        (project / ".kirak" / f"{name}.schema.json").write_text(json.dumps({"x-kirak-version": "0.0.1"}),
                                                               encoding="utf-8")
    assert run_cli(["info"]).stderr == (
        "warn   A schema in .kirak/ was exported from another Kirak version; run `kirak schema` to update it."
        " (2 warnings)\n")


def test_info_dims_none(project, monkeypatch):
    monkeypatch.setenv("FORCE_COLOR", "1")
    assert f"{DIM}none" in run_cli(["info"]).stdout


# ---------------------------------------------------------------------------
# kirak env
# ---------------------------------------------------------------------------

def _names_file(tmp_path, *names) -> str:
    path = tmp_path / "names.txt"
    path.write_text("\n".join(names) + "\n", encoding="utf-8")
    return str(path)


def test_env_names_the_missing_required_variables_and_keeps_its_exit_code(project, tmp_path):
    result = run_cli(["env", "--env-names-file", _names_file(tmp_path, "KIRAK_AUTH_JWT_SECRET_KEY")])
    assert result.exit_code == output.EXIT_PROBLEMS
    assert "error  1 required variable is not set: KIRAK_AUTH_VERIFICATION_KEY\n" in result.stdout
    assert "`kirak env push`" in result.stdout
    assert "\x1b[" not in result.stdout + result.stderr


def test_env_names_each_missing_variable_once_in_text_and_keeps_every_problem_in_json(project, tmp_path):
    names = _names_file(tmp_path, "KIRAK_AUTH_JWT_SECRET_KEY")
    text = run_cli(["env", "--env-names-file", names])
    assert (text.stdout + text.stderr).count("KIRAK_AUTH_VERIFICATION_KEY") == 2  # its table row and the summary
    assert "Code: env_missing" not in text.stderr
    data = json.loads(run_cli(["env", "--json", "--env-names-file", names]).stdout)
    assert [p["path"] for p in data["problems"]] == ["KIRAK_AUTH_VERIFICATION_KEY"]


def test_env_says_ok_when_every_required_variable_is_set(project, tmp_path):
    names = _names_file(tmp_path, "KIRAK_AUTH_JWT_SECRET_KEY", "KIRAK_AUTH_VERIFICATION_KEY")
    result = run_cli(["env", "--env-names-file", names])
    assert result.exit_code == output.EXIT_OK
    assert result.stdout.endswith("ok     Every required variable is set.\n")


def test_env_colours_set_optional_and_missing(project, tmp_path, monkeypatch):
    monkeypatch.setenv("FORCE_COLOR", "1")
    out = run_cli(["env", "--env-names-file", _names_file(tmp_path, "KIRAK_AUTH_JWT_SECRET_KEY")]).stdout
    lines = {line.split()[0]: line for line in out.splitlines() if line.startswith("KIRAK_")}
    assert f"{GREEN}yes" in lines["KIRAK_AUTH_JWT_SECRET_KEY"]
    assert f"{RED}no" in lines["KIRAK_AUTH_VERIFICATION_KEY"]
    assert f"{DIM}no" in lines["KIRAK_REDIS_URL"]


def test_env_keeps_alternatives_and_where_to_find_a_secret():
    variable = {"name": "OPENAI_API_KEY", "alternatives": ["OPENAI_KEY"], "set": True, "required": True,
                "needed_by": "ai (OpenAI models)", "label": "API key", "where": "https://platform.example/keys"}
    out = _laid_out(env_command._render([variable]), 200)
    assert "OPENAI_API_KEY (or OPENAI_KEY)" in out
    assert "API key: https://platform.example/keys" in out


# ---------------------------------------------------------------------------
# kirak modules / providers / catalog
# ---------------------------------------------------------------------------

def test_modules_off_a_terminal_never_wraps(project):
    lines = run_cli(["modules"]).stdout.splitlines()
    rows = run_cli(["modules", "--json"]).envelope["data"]
    assert lines[0].split() == ["MODULE", "INSTALLED", "PROVIDERS", "ENABLED", "EXTRA", "SUMMARY"]
    assert len(lines) == len(rows) + 1


def test_modules_wrap_only_the_summary_on_a_narrow_terminal(project):
    rows = run_cli(["modules", "--json"]).envelope["data"]
    lines = _laid_out(catalog_command._render_modules(rows), 80).splitlines()
    assert len(lines) > len(rows) + 1
    assert all(len(line) <= 80 for line in lines)
    starts = [line.split()[0] for line in lines[1:] if not line.startswith(" ")]
    assert starts == [m["name"] for m in rows]


def test_providers_is_a_table_without_kind_for_a_module_with_no_kinds(project):
    lines = run_cli(["providers", "payments"]).stdout.splitlines()
    assert lines[0].split() == ["TYPE", "INSTALLED", "EXTRA", "SUMMARY"]
    assert any(line.split()[0] == "stripe" for line in lines[1:])


def test_providers_shows_kind_for_a_module_with_kinds(project):
    lines = run_cli(["providers", "notifications"]).stdout.splitlines()
    assert lines[0].split() == ["KIND", "TYPE", "INSTALLED", "EXTRA", "SUMMARY"]
    assert any(line.split()[:2] == ["email", "sendgrid"] for line in lines[1:])


def test_catalog_points_to_json_with_a_hint(project):
    assert "\nhint   Use --json for the full document" in run_cli(["catalog"]).stdout


# ---------------------------------------------------------------------------
# kirak validate
# ---------------------------------------------------------------------------

def test_validate_text_puts_each_file_s_problems_under_its_heading():
    problems = [error("a", "one", "models/posts.json", "posts.schema"), warning("b", "two", "kirak.json"),
                error("c", "three", "models/posts.json"), warning("d", "four"),
                warning("b", "two", "kirak.json")]
    assert _laid_out(problems_by_file(problems), 100).splitlines() == [
        "warn   four",
        "",
        "models/posts.json",
        "error  one (posts.schema)",
        "       Code: a",
        "error  three",
        "       Code: c",
        "",
        "kirak.json",
        "warn   two (2 warnings)",
    ]


def test_validate_text_groups_problems_of_two_files(project):
    (project / "kirak.json").write_text(json.dumps({"database": {"type": "sqlite", "name": "shop.db"}, "bogus": 1}),
                                        encoding="utf-8")
    (project / "models" / "posts.json").write_text(
        json.dumps({"table": "posts", "schema": {"title": {"type": "bogus"}}, "indexes": [{"columns": ["title"]}]}),
        encoding="utf-8")
    result = run_cli(["validate", "models,manifest"])
    lines = result.stderr.splitlines()
    assert "kirak.json" in lines and "models/posts.json" in lines
    assert "(models/posts.json" not in result.stderr
    assert json.loads(run_cli(["validate", "models,manifest", "--json"]).stdout)["problems"][0]["file"]


def test_validate_summary_uses_labels_and_plurals(project):
    (project / "models" / "posts.json").write_text(
        json.dumps({"table": "posts", "schema": {"title": {"type": "bogus"}}, "indexes": [{"columns": ["title"]}]}),
        encoding="utf-8")
    result = run_cli(["validate", "models"])
    assert result.exit_code == output.EXIT_PROBLEMS
    assert "error  1 error, 0 warnings.\n" in result.stdout
    assert "(s)" not in result.stdout


def test_validate_with_no_problems_says_ok(project, monkeypatch):
    monkeypatch.chdir(project)
    for path in (project / "migrations").glob("*.sql"):
        path.unlink()  # the fixture's file has no snapshot
    assert run_cli(["db", "makemigrations"]).exit_code == 0
    assert run_cli(["validate", "models"]).stdout.endswith("ok     No problems found.\n")


# ---------------------------------------------------------------------------
# kirak fmt / schema
# ---------------------------------------------------------------------------

def test_fmt_check_lists_the_unformatted_files_in_an_error_block(project):
    result = run_cli(["fmt", "--check"])
    assert result.exit_code == 1
    assert result.stderr.startswith("error  3 files not canonically formatted:\n       kirak.json\n")
    assert "       Run `kirak fmt` to format them.\n" in result.stderr


def test_fmt_ends_with_an_ok_line_and_its_count(project):
    result = run_cli(["fmt"])
    assert result.exit_code == 0
    assert result.stdout.endswith("ok     Formatted 3 files.\n")
    assert run_cli(["fmt"]).stdout == "ok     3 files already canonically formatted.\n"
    assert run_cli(["fmt", "--check"]).stdout == "ok     3 files canonically formatted.\n"


def test_fmt_reports_invalid_json_with_the_error_label(project):
    (project / "models" / "tags.json").write_text("{", encoding="utf-8")
    result = run_cli(["fmt"])
    assert result.exit_code == 1
    assert "error  models" in result.stderr and "error:" not in result.stderr


def test_schema_writes_with_an_ok_line(project):
    result = run_cli(["schema"])
    assert result.exit_code == 0
    assert result.stdout.startswith("ok     Wrote ") and ".kirak" in result.stdout


def test_schema_print_stays_raw_json(project):
    result = run_cli(["schema", "--print", "manifest"])
    assert json.loads(result.stdout)["title"]
    assert result.stderr == ""


def test_an_unknown_schema_is_an_error_block(project):
    result = run_cli(["schema", "--print", "nope"])
    assert result.exit_code == output.EXIT_USAGE
    assert result.stderr.startswith("error  Unknown schema 'nope'.")


# ---------------------------------------------------------------------------
# kirak new / run / not a project
# ---------------------------------------------------------------------------

def test_new_ends_with_ok_and_the_next_commands(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    out = run_cli(["new", "demo"]).stdout
    tail = out[out.index("ok     Created project demo in "):].splitlines()
    assert tail[1:3] == ["       Next steps:", "         cd demo"]
    assert tail[-1].startswith("         kirak run ")


def test_new_errors_use_the_error_label(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "demo").mkdir()
    result = run_cli(["new", "demo"])
    assert result.exit_code == output.EXIT_PROBLEMS
    assert result.stderr.startswith("error  Directory ") and "ERROR:" not in result.stderr


def test_new_an_invalid_name_says_what_to_do_under_the_cause(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = run_cli(["new", "bad name"])
    assert result.exit_code == output.EXIT_USAGE
    assert result.stderr.splitlines()[1] == "       Choose another name."


@pytest.fixture
def served(project, monkeypatch):
    (project / "main.py").write_text("app = None\n", encoding="utf-8")
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append(app))
    return calls


def test_run_prints_a_dim_banner_with_the_docs_url(served, monkeypatch):
    monkeypatch.setenv("FORCE_COLOR", "1")
    result = run_cli(["run"])
    assert result.exit_code == 0 and served == ["main:app"]
    assert f"{DIM}Serving http://127.0.0.1:8000  (docs: http://127.0.0.1:8000/docs)" in result.stderr


def test_run_banner_follows_the_docs_settings(project, served):
    (project / "kirak.json").write_text(json.dumps({"docs": {"path": "/agent-docs"}}), encoding="utf-8")
    assert "(docs: http://127.0.0.1:8000/agent-docs)" in run_cli(["run"]).stderr
    (project / "kirak.json").write_text(json.dumps({"docs": {"enabled": False}}), encoding="utf-8")
    # The banner alone, no docs URL; migration warnings, if any, come before it
    assert run_cli(["run"]).stderr.splitlines()[-1] == "Serving http://127.0.0.1:8000"


def test_run_errors_are_error_blocks(served, monkeypatch):
    monkeypatch.setenv("PORT", "web")
    result = run_cli(["run"])
    assert result.exit_code == output.EXIT_USAGE
    assert result.stderr.startswith("error  PORT='web' is not a port number.")
    assert result.stderr.endswith("       Code: invalid_port\n")


def test_not_a_project_says_what_to_do_under_the_cause(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    lines = run_cli(["info"]).stderr.splitlines()
    assert lines[0].startswith("error  No Kirak project found in ")
    assert lines[1].startswith("       Create one with `kirak new NAME`")
    assert lines[2] == "       Code: not_a_project"


def test_not_a_project_json_keeps_the_advice_in_hint(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    [problem] = run_cli(["info", "--json"]).envelope["problems"]
    assert problem["code"] == "not_a_project" and "\n" not in problem["message"]
    assert problem["hint"].startswith("Create one with `kirak new NAME`")

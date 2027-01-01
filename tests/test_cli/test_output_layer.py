# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The shared text output of every command (kirak.cli.output): labels in a 7-column gutter,
error blocks, merged warnings, colour and wrapping per stream, the render contract and
redaction before layout."""
import io
import json

import pytest
import typer

from kirak.cli import output
from kirak.core.problems import error, warning
from kirak.core.redact import Redactor

SECRET = "s3cr3t-value-that-is-long-enough"


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.fixture(autouse=True)
def _plain_env(monkeypatch):
    for name in ("NO_COLOR", "FORCE_COLOR", "COLUMNS", "TTY_COMPATIBLE", "TTY_INTERACTIVE"):
        monkeypatch.delenv(name, raising=False)


def _stderr_of(content, capsys) -> str:
    output.echo(content, Redactor(), err=True)
    return capsys.readouterr().err


def test_an_error_is_a_block_cause_what_to_do_and_code(capsys):
    problem = error("NOT_LOGGED_IN", "Not logged in.", hint="Log in with your Kirak account.",
                    next="kirak login --no-wait")
    assert _stderr_of(output.problems_view([problem]), capsys) == (
        "error  Not logged in.\n"
        "       Log in with your Kirak account.\n"
        "       next: kirak login --no-wait\n"
        "       Code: NOT_LOGGED_IN\n"
    )


def test_an_unknown_code_still_gets_the_block(capsys):
    problem = error("SOMETHING_STUDIO_ADDED", "Studio said no", file="kirak.json", path="deploy")
    assert _stderr_of(output.problems_view([problem]), capsys) == (
        "error  Studio said no (kirak.json:deploy)\n"
        "       Code: SOMETHING_STUDIO_ADDED\n"
    )


def test_a_warning_is_a_warn_line_without_a_code(capsys):
    problem = warning("no_models", "No models", hint="Add models/.")
    expected = "warn   No models\n       Add models/.\n"
    assert _stderr_of(output.problems_view([problem]), capsys) == expected


def test_warnings_that_say_the_same_print_once_with_their_count(capsys):
    problems = [warning("schemas_stale", "A schema is stale.", file=f".kirak/{name}.json", hint="Run it.")
                for name in ("models", "kirak", "agents")]
    assert _stderr_of(output.problems_view(problems), capsys) == (
        "warn   A schema is stale. (3 warnings)\n"
        "       Run it.\n"
    )


def test_warnings_of_one_code_that_say_different_things_print_each(capsys):
    problems = [warning("env_missing", "A is not set", path="A"), warning("env_missing", "B is not set", path="B")]
    assert _stderr_of(output.problems_view(problems), capsys) == "warn   A is not set\nwarn   B is not set\n"


def test_a_location_the_message_already_names_is_not_repeated(capsys):
    problem = warning("env_missing", "KEY is not set", file=".env", path="KEY")
    assert _stderr_of(output.problems_view([problem]), capsys) == "warn   KEY is not set (.env)\n"


def test_a_location_inside_another_word_is_still_shown(capsys):
    problem = warning("w", "The value is invalid", path="id")
    assert _stderr_of(output.problems_view([problem]), capsys) == "warn   The value is invalid (id)\n"


def test_errors_are_never_merged_and_order_is_kept(capsys):
    problems = [error("schema_required", "a missing", file="a.json"), warning("w", "one"),
                error("schema_required", "b missing", file="b.json"), warning("w", "two")]
    lines = _stderr_of(output.problems_view(problems), capsys).splitlines()
    assert lines == ["error  a missing (a.json)", "       Code: schema_required",
                     "warn   one",
                     "error  b missing (b.json)", "       Code: schema_required",
                     "warn   two"]


def test_json_keeps_every_merged_warning():
    problems = [warning("schemas_stale", "one"), warning("schemas_stale", "two")]
    text, code = output.json_envelope("info", lambda: ({}, problems), Redactor)
    assert code == output.EXIT_OK
    assert [p["message"] for p in json.loads(text)["problems"]] == ["one", "two"]


def test_off_a_terminal_there_is_no_colour_and_no_wrapping(capsys):
    long_text = "word " * 60
    err = _stderr_of(output.error(long_text.strip(), "fix it"), capsys)
    assert "\x1b[" not in err
    assert err.splitlines() == ["error  " + long_text.strip(), "       fix it"]


@pytest.mark.parametrize("make, code", [(output.error, "\x1b[1;31merror"),
                                        (output.warn, "\x1b[33mwarn"),
                                        (output.ok, "\x1b[32mok"),
                                        (output.hint, "\x1b[2mhint")])
def test_each_label_has_its_colour_with_force_color(monkeypatch, capsys, make, code):
    monkeypatch.setenv("FORCE_COLOR", "1")
    assert _stderr_of(make("text"), capsys).startswith(code)


def test_no_color_turns_colour_off_on_a_terminal(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    terminal = _Terminal()
    monkeypatch.setattr("sys.stderr", terminal)
    output.echo(output.warn("careful"), Redactor(), err=True)
    assert "\x1b[33m" not in terminal.getvalue() and "careful" in terminal.getvalue()


def test_colour_is_decided_per_stream(monkeypatch, capsys):
    terminal = _Terminal()
    monkeypatch.setattr("sys.stderr", terminal)
    output.echo(output.warn("on the terminal"), Redactor(), err=True)
    output.echo(output.ok("into a pipe"), Redactor())
    assert "\x1b[33m" in terminal.getvalue()
    assert "\x1b[" not in capsys.readouterr().out


def test_a_terminal_wraps_with_continuation_lines_under_the_text(monkeypatch):
    monkeypatch.setenv("COLUMNS", "40")
    monkeypatch.setenv("NO_COLOR", "1")
    terminal = _Terminal()
    monkeypatch.setattr("sys.stdout", terminal)
    output.echo(output.ok("alpha beta gamma delta epsilon zeta eta theta iota kappa"), Redactor())
    lines = terminal.getvalue().splitlines()
    assert len(lines) > 1 and lines[0].startswith("ok     alpha")
    assert all(line.startswith(" " * output.LABEL_WIDTH) and len(line) <= 40 for line in lines[1:])
    assert all(line == line.rstrip() for line in lines)


def test_a_word_longer_than_the_terminal_is_never_split(monkeypatch):
    monkeypatch.setenv("COLUMNS", "40")
    terminal = _Terminal()
    monkeypatch.setattr("sys.stderr", terminal)
    url = "https://studio.kirak.dev/auth/activate?user_code=ABCD-1234"
    output.echo(output.error("Open the page:", url), Redactor(), err=True)
    assert "       " + url in terminal.getvalue()


def _run_text(render, data, redactor=Redactor()):
    with pytest.raises(typer.Exit) as exited:
        output.run("info", False, lambda: (data, []), render, lambda: redactor)
    return exited.value.exit_code


def test_a_str_render_is_printed_as_it_is(capsys):
    text = "[bold]not markup[/bold]  :smile:  " + "x" * 300
    assert _run_text(lambda data: data, text) == output.EXIT_OK
    assert capsys.readouterr().out == text + "\n"


def test_a_rich_render_is_laid_out(capsys):
    from rich.table import Table

    def render(rows):
        table = Table("name", "value", box=None)
        for name, value in rows:
            table.add_row(name, value)
        return table

    _run_text(render, [("alpha", "1"), ("beta", "2")])
    out = capsys.readouterr().out
    assert "alpha" in out and "beta" in out and "\x1b[" not in out


def test_a_secret_in_a_table_cell_narrower_than_it_is_still_masked(monkeypatch):
    from rich.table import Table

    def render(data):
        table = Table("key", "value", width=30)
        table.add_row(data["key"], data["value"])
        return table

    monkeypatch.setenv("COLUMNS", "30")
    terminal = _Terminal()
    monkeypatch.setattr("sys.stdout", terminal)
    _run_text(render, {"key": "DATABASE_URL", "value": SECRET}, Redactor([SECRET]))
    shown = terminal.getvalue()
    assert "***" in shown
    assert SECRET[:10] not in shown and SECRET[-10:] not in shown


def test_problems_are_masked_in_text(capsys):
    problems = [error("command_failed", f"could not connect with {SECRET}")]
    with pytest.raises(typer.Exit):
        output.run("info", False, lambda: (None, problems), str, lambda: Redactor([SECRET]))
    err = capsys.readouterr().err
    assert SECRET not in err and "***" in err


def _table(rows):
    from rich.table import Table

    table = Table("name", "value", box=None)
    for name, value in rows:
        table.add_row(name, value)
    return table


def test_laid_out_lines_have_no_trailing_spaces_off_a_terminal(capsys):
    output.echo(_table([("a-long-name", "1"), ("b", "a-long-value")]), Redactor())
    lines = capsys.readouterr().out.splitlines()
    # Rich pads "1" to the width of "a-long-value".
    assert lines[1].endswith("a-long-name  1")
    assert all(line == line.rstrip() for line in lines)


def test_stripping_trailing_spaces_keeps_the_colour_codes(monkeypatch):
    monkeypatch.setenv("COLUMNS", "80")
    terminal = _Terminal()
    monkeypatch.setattr("sys.stderr", terminal)
    output.echo(output.Gutter([(output.ERROR_LABEL, "broken", ""), ("", "Code: x", "dim")]), Redactor(), err=True)
    assert terminal.getvalue() == "\x1b[1;31merror\x1b[0m  broken\n       \x1b[2mCode: x\x1b[0m\n"


def test_echo_problems_masks_and_lays_out_like_run(capsys):
    output.echo_problems([error("command_failed", f"could not connect with {SECRET}", hint=f"not {SECRET}")],
                         Redactor([SECRET]))
    err = capsys.readouterr().err
    assert SECRET not in err
    assert err.splitlines() == ["error  could not connect with ***", "       not ***", "       Code: command_failed"]


BLOCKED = "DLL load failed while importing rpds: An Application Control policy has blocked this file."


def _problem_of(exc: Exception) -> dict:
    def compute():
        raise exc

    text, code = output.json_envelope("validate models", compute, Redactor)
    assert code == output.EXIT_PROBLEMS
    return json.loads(text)["problems"][0]


def test_a_package_windows_blocked_names_the_earlier_release_to_install(monkeypatch):
    monkeypatch.setattr("importlib.metadata.packages_distributions", lambda: {"rpds": ["rpds-py", "rpds-py"]})
    monkeypatch.setattr("importlib.metadata.version", {"rpds-py": "2026.12.2"}.__getitem__)
    problem = _problem_of(ImportError(BLOCKED, name="rpds.rpds"))
    assert problem["code"] == "command_failed" and BLOCKED in problem["message"]
    assert "Windows" in problem["hint"] and "rpds-py 2026.12.2" in problem["hint"]
    assert problem["next"] == 'pip install "rpds-py<2026.12.2"'


def test_a_blocked_file_of_an_unknown_package_still_gets_the_hint(monkeypatch):
    monkeypatch.setattr("importlib.metadata.packages_distributions", dict)
    problem = _problem_of(ImportError(BLOCKED, name="_native"))
    assert "_native" in problem["hint"] and "next" not in problem


@pytest.mark.parametrize("exc", [
    ImportError("DLL load failed while importing rpds: The specified module could not be found.", name="rpds"),
    ImportError("MySQL support requires asyncmy, which was blocked by Windows Application Control"),
    ValueError("Application Control"),
])
def test_any_other_failure_gets_no_blocked_package_hint(exc):
    problem = _problem_of(exc)
    assert "hint" not in problem and "next" not in problem


def test_a_command_can_render_its_own_problems_in_text(capsys):
    problems = [warning("w", f"leaks {SECRET}", "kirak.json")]
    with pytest.raises(typer.Exit):
        output.run("info", False, lambda: ({}, problems), str, lambda: Redactor([SECRET]),
                   problems_render=lambda shown: "\n".join(f"{p.file}: {p.message}" for p in shown))
    assert capsys.readouterr().err == "kirak.json: leaks ***\n"


def test_json_ignores_the_command_s_problems_render(capsys):
    problems = [warning("w", "one", "kirak.json")]
    with pytest.raises(typer.Exit):
        output.run("info", True, lambda: ({}, problems), str, Redactor, problems_render=lambda shown: "custom")
    assert json.loads(capsys.readouterr().out)["problems"][0]["message"] == "one"


def test_a_labelled_line_is_plain_off_a_terminal():
    assert output.labelled_line(output.WARN_LABEL, "careful", err=True) == "warn   careful"


def test_a_labelled_line_is_coloured_on_a_terminal_unless_no_color(monkeypatch):
    monkeypatch.setattr("sys.stderr", _Terminal())
    assert output.labelled_line(output.WARN_LABEL, "careful", err=True) == "\x1b[33mwarn\x1b[0m   careful"
    monkeypatch.setenv("NO_COLOR", "1")
    assert output.labelled_line(output.WARN_LABEL, "careful", err=True) == "warn   careful"


def test_force_color_colours_a_labelled_line_off_a_terminal(monkeypatch):
    monkeypatch.setenv("FORCE_COLOR", "1")
    assert output.labelled_line(output.OK_LABEL, "done").startswith("\x1b[32mok\x1b[0m")

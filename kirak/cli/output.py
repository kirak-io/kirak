# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Output of the facts commands (kirak info, kirak db status --json, ...).

With --json, stdout carries exactly one JSON document -- the envelope below -- and
nothing else; anything printed while the command runs goes to stderr instead:

    {
      "kirak_version": "x.y.z",
      "command": "info",
      "ok": true,                 false when any problem is an error
      "data": {...},              command-specific; null when the command could not run
      "problems": [ {"severity", "code", "message", "file", "path", "hint", "next"} ],
      "update_available": null    or {"installed", "latest", "security", "supported", "platform"}
    }

A problem's `hint` (text for people) and `next` (the command to run next) appear only when set.
`update_available` comes from the CLI's release cache (kirak.cli.update_notice), never a request.

Text output: results go to stdout, problems to stderr. Each line starts with a label in a
7-column gutter (error, warn, ok, hint); its continuation lines are indented under the text:

    error  Not logged in.
           Log in with your Kirak account.
           next: kirak login --no-wait
           Code: NOT_LOGGED_IN
    warn   A schema in .kirak/ was exported from another Kirak version; run `kirak schema` to
           update it. (7 warnings)

An error is a block: the cause, what to do (`hint`, `next`), and its code. Warnings that say the
same (code, message, hint and next) print once, with their count. Colour
only on a stream that is a terminal: off with NO_COLOR, on with FORCE_COLOR. A terminal wraps
lines to its width; anything else (a pipe, a file, CI) never wraps. Rich lays the text out and
is imported only here, on the text path: --json never loads it.

Exit codes: 0 no errors (warnings allowed), 1 the command ran and found errors,
2 usage error or not a Kirak project. The envelope and the problem codes are a public
contract.

Every byte written passes through the Redactor, so no secret value from the process
environment or the project's .env can reach the output.
"""
from __future__ import annotations

import contextlib
import dataclasses
import itertools
import json
import os
import re
import sys
import textwrap
from typing import Any, Callable, Dict, Iterator, List, NoReturn, Optional, Tuple

import typer

from kirak.__version__ import __version__
from kirak.cli import update_notice
from kirak.cli.project import NOT_A_PROJECT  # noqa: F401 -- part of this module's codes
from kirak.core.problems import ERROR, WARNING, CommandError, Problem, UsageError, has_errors
from kirak.core.redact import Redactor

EXIT_OK = 0
EXIT_PROBLEMS = 1
EXIT_USAGE = 2
EXIT_INTERRUPTED = 130  # 128 + SIGINT, as shells report Ctrl+C

COMMAND_FAILED = "command_failed"

# In Windows' own message when Smart App Control, AppLocker or WDAC refuses a file.
_APPLICATION_CONTROL = "Application Control"
_BLOCKED_HINT = ("Windows blocked a file of {package}. Smart App Control does this to unsigned files it "
                 "does not know yet, often those of a new release; an earlier release usually loads.")

# (data, problems) -- what a command's compute step returns.
Result = Tuple[Any, List[Problem]]

# Line labels. Each is printed in a gutter of LABEL_WIDTH columns.
ERROR_LABEL = "error"
WARN_LABEL = "warn"
OK_LABEL = "ok"
HINT_LABEL = "hint"
LABEL_WIDTH = 7
_LABEL_STYLES = {ERROR_LABEL: "bold red", WARN_LABEL: "yellow", OK_LABEL: "green",
                 HINT_LABEL: "dim"}
_DIM = "dim"
# The same colours as ANSI codes, for labelled_line (no Rich).
_LABEL_ANSI = {ERROR_LABEL: "\x1b[1;31m", WARN_LABEL: "\x1b[33m", OK_LABEL: "\x1b[32m", HINT_LABEL: "\x1b[2m"}
_ANSI_RESET = "\x1b[0m"
# Off a terminal nothing wraps: pipes, grep, CI logs and tests get whole lines.
_NO_WRAP_WIDTH = 10_000
_MIN_TEXT_WIDTH = 20

# (label, text, style): one row of a Gutter; label "" continues the row above.
Row = Tuple[str, str, str]


def exit_code(problems: List[Problem]) -> int:
    return EXIT_PROBLEMS if has_errors(problems) else EXIT_OK


def envelope(command: str, data: Any, problems: List[Problem]) -> dict:
    return {
        "kirak_version": __version__,
        "command": command,
        "ok": not has_errors(problems),
        "data": data,
        "problems": [p.to_dict() for p in problems],
        "update_available": update_notice.update_available(),
    }


class Gutter:
    """Labelled lines (a Rich renderable): each label in the LABEL_WIDTH gutter, its text
    wrapped to the width left after it, so continuation lines stay under the text. A word longer
    than that (a URL, a command) is never split: it stays whole to be copied."""

    def __init__(self, rows: List[Row]) -> None:
        self.rows = rows

    def __rich_console__(self, console: Any, options: Any) -> Iterator[Any]:
        from rich.text import Text

        width = max(options.max_width - LABEL_WIDTH, _MIN_TEXT_WIDTH)
        lines = []
        for label, text, style in self.rows:
            for index, line in enumerate(_wrapped(text, width)):
                shown = label if index == 0 else ""
                gutter = (shown, _LABEL_STYLES.get(shown, ""))
                lines.append(Text.assemble(gutter, " " * (LABEL_WIDTH - len(shown)), (line, style)))
        # Already wrapped: Rich must not wrap or crop these lines again.
        yield Text("\n", no_wrap=True, overflow="ignore").join(lines)


def _wrapped(text: str, width: int) -> List[str]:
    """`text` in lines of at most `width` columns, broken between words only."""
    lines = []
    for line in text.rstrip().split("\n"):
        if len(line) <= width:
            lines.append(line.rstrip())
            continue
        words = textwrap.wrap(line, width, break_long_words=False, break_on_hyphens=False)
        lines.extend(words or [""])
    return lines


def _labelled(label: str, text: str, details: Tuple[str, ...]) -> Gutter:
    return Gutter([(label, text, ""), *(("", detail, "") for detail in details)])


def error(text: str, *details: str) -> Gutter:
    return _labelled(ERROR_LABEL, text, details)


def warn(text: str, *details: str) -> Gutter:
    return _labelled(WARN_LABEL, text, details)


def ok(text: str, *details: str) -> Gutter:
    return _labelled(OK_LABEL, text, details)


def hint(text: str, *details: str) -> Gutter:
    return _labelled(HINT_LABEL, text, details)


def labelled_line(label: str, text: str, err: bool = False) -> str:
    """One labelled line as a plain string, for paths that must not load Rich (they also run with
    --json). The label is coloured as `echo` colours it: on a terminal or with FORCE_COLOR, never
    with NO_COLOR. Print it with color=True, so click keeps that decision."""
    stream = sys.stderr if err else sys.stdout
    shown = label
    if not os.environ.get("NO_COLOR") and (os.environ.get("FORCE_COLOR") or stream.isatty()):
        shown = f"{_LABEL_ANSI[label]}{label}{_ANSI_RESET}"
    return shown + " " * (LABEL_WIDTH - len(label)) + text


def warn_line(text: str) -> None:
    """A warning on stderr for paths that must not load Rich (they also run with --json)."""
    # Not typer.echo: it writes past the sys.stderr a live list puts in place, onto the list's running row
    print(labelled_line(WARN_LABEL, text, err=True), file=sys.stderr)


def _console(stream: Any) -> Any:
    """A console for one stream: Rich decides colour (a terminal, NO_COLOR, FORCE_COLOR); only a
    terminal wraps."""
    from rich.console import Console

    width = None if stream.isatty() else _NO_WRAP_WIDTH
    return Console(file=stream, width=width, highlight=False, emoji=False, markup=False)


def echo(content: Any, redactor: Redactor, err: bool = False) -> None:
    """Print `content` -- text, or a Rich renderable -- to stdout (results) or stderr (progress,
    warnings, errors), masked. Text is printed as it is: no markup, no wrapping. A renderable's
    data must be masked before it is built (wrapping can split a secret across lines); its
    laid-out text is masked again here, and loses the spaces Rich pads lines with (table cells)."""
    if isinstance(content, str):
        typer.echo(redactor.mask(content), err=err)
        return
    console = _console(sys.stderr if err else sys.stdout)
    with console.capture() as captured:
        console.print(content, crop=False)
    # color=True: Rich already decided whether to colour; click must not strip it again.
    text = "\n".join(line.rstrip() for line in captured.get().split("\n"))
    typer.echo(redactor.mask(text), err=err, nl=False, color=True)


def _named_in(part: str, message: str) -> bool:
    """Whether `message` names `part` as a whole word (a path `id` is not named by "invalid")."""
    return re.search(rf"(?<![\w.]){re.escape(part)}(?![\w.])", message) is not None


def _location(problem: Problem) -> str:
    where = ":".join(part for part in (problem.file, problem.path) if part and not _named_in(part, problem.message))
    return f" ({where})" if where else ""


def _what_to_do(hint_text: str, next_command: str) -> List[Row]:
    rows = []
    if hint_text:
        rows.append(("", hint_text, ""))
    if next_command:
        rows.append(("", f"next: {next_command}", ""))
    return rows


def _problem_rows(problem: Problem) -> List[Row]:
    """An error block (cause, what to do, `Code: X`), or a warn line with what to do."""
    label = ERROR_LABEL if problem.severity == ERROR else WARN_LABEL
    rows = [(label, problem.message + _location(problem), "")]
    rows.extend(_what_to_do(problem.hint, problem.next))
    if label == ERROR_LABEL and problem.code:
        rows.append(("", f"Code: {problem.code}", _DIM))
    return rows


def _merged_rows(warnings: List[Problem]) -> List[Row]:
    """Warnings that say the same as one line: the message, the count, and what to do."""
    if len(warnings) == 1:
        return _problem_rows(warnings[0])
    first = warnings[0]
    rows = [(WARN_LABEL, f"{first.message} ({len(warnings)} warnings)", "")]
    rows.extend(_what_to_do(first.hint, first.next))
    return rows


def _grouped(problems: List[Problem]) -> List[List[Problem]]:
    """The problems in order, each warning in the group of the first warning that says the same
    (code, message, hint and next)."""
    groups: List[List[Problem]] = []
    warnings: Dict[Tuple[str, str, str, str], List[Problem]] = {}
    for problem in problems:
        if problem.severity != WARNING:
            groups.append([problem])
            continue
        key = (problem.code, problem.message, problem.hint, problem.next)
        if key not in warnings:
            warnings[key] = []
            groups.append(warnings[key])
        warnings[key].append(problem)
    return groups


def problems_view(problems: List[Problem]) -> Gutter:
    """The problems as text: error blocks, and one line per warning code."""
    rows: List[Row] = []
    for group in _grouped(problems):
        rows.extend(_merged_rows(group))
    return Gutter(rows)


def _blocked_package_help(exc: Exception) -> Dict[str, str]:
    """The hint, and the command when the package is known, for a package file that Windows
    refused to load; empty for any other failure."""
    if not isinstance(exc, ImportError) or not exc.name or _APPLICATION_CONTROL not in str(exc):
        return {}
    from importlib import metadata

    module = exc.name.split(".")[0]
    packages = metadata.packages_distributions().get(module)
    if not packages:
        return {"hint": _BLOCKED_HINT.format(package=module)}
    package = packages[0]
    version = metadata.version(package)
    return {"hint": _BLOCKED_HINT.format(package=f"{package} {version}"),
            "next": f'pip install "{package}<{version}"'}


def _evaluate(compute: Callable[[], Result], stdout_target: Any) -> Tuple[Any, List[Problem], int]:
    """Run `compute` with stray prints sent to `stdout_target`: (data, problems, exit code).
    A UsageError (exit 2), a CommandError (exit 1) or any other failure becomes a problem, never a
    traceback."""
    data: Any = None
    try:
        with contextlib.redirect_stdout(stdout_target):
            data, problems = compute()
        return data, problems, exit_code(problems)
    except UsageError as exc:
        return None, [Problem(ERROR, exc.code, str(exc), hint=exc.hint, next=exc.next)], EXIT_USAGE
    except CommandError as exc:
        return None, [Problem(ERROR, exc.code, str(exc), hint=exc.hint, next=exc.next)], EXIT_PROBLEMS
    except Exception as exc:  # reported in the envelope, not as a traceback
        problem = Problem(ERROR, COMMAND_FAILED, f"{type(exc).__name__}: {exc}", **_blocked_package_help(exc))
        return None, [problem], EXIT_PROBLEMS


def _masked(problems: List[Problem], redactor: Redactor) -> List[Problem]:
    return [dataclasses.replace(p, message=redactor.mask_free_text(p.message), hint=redactor.mask_free_text(p.hint))
            for p in problems]


def echo_problems(problems: List[Problem], redactor: Redactor, err: bool = True) -> None:
    """Print the problems as `run` does (error blocks, merged warnings), masked before layout."""
    echo(problems_view(_masked(problems, redactor)), redactor, err=err)


def json_envelope(
    command: str,
    compute: Callable[[], Result],
    redactor_for: Callable[[], Redactor],
) -> Tuple[str, int]:
    """The `--json` output of a command, as text, and its exit code, without printing: what
    `run(..., as_json=True)` writes. Library prints go to stderr, so a caller using stdout
    for something else (the dev MCP server's protocol) is never disturbed."""
    data, problems, code = _evaluate(compute, sys.stderr)
    redactor = redactor_for()
    text = json.dumps(envelope(command, data, _masked(problems, redactor)), indent=2, default=str)
    return redactor.mask(text), code


def run(
    command: str,
    as_json: bool,
    compute: Callable[[], Result],
    render: Callable[[Any], Any],
    redactor_for: Callable[[], Redactor],
    problems_render: Optional[Callable[[List[Problem]], Any]] = None,
) -> NoReturn:
    """Run `compute`, write its result as text or as the JSON envelope, and exit.

    `render` turns data into the human-readable output, text or a Rich renderable (see `echo`);
    it gets the data masked and is not called when the command could not run. `redactor_for`
    builds the Redactor once the project (and its .env) is known -- it is called after
    `compute`, whether it succeeded or not. `problems_render` lays out the problems (masked) as
    text instead of `problems_view`, for a command that arranges them itself; --json ignores it.
    """
    if as_json:
        text, code = json_envelope(command, compute, redactor_for)
        typer.echo(text)
        raise typer.Exit(code=code)

    data, problems, code = _evaluate(compute, sys.stdout)
    redactor = redactor_for()
    if data is not None and code != EXIT_USAGE:
        rendered = render(_masked_data(data, redactor))
        if not (isinstance(rendered, str) and rendered == ""):  # "" is no result, not an empty line
            echo(rendered, redactor)
    if problems:
        echo((problems_render or problems_view)(_masked(problems, redactor)), redactor, err=True)
    raise typer.Exit(code=code)


def _masked_data(data: Any, redactor: Redactor) -> Any:
    """`data` with every string masked, so a renderer never lays out a secret."""
    if isinstance(data, str):
        return redactor.mask(data)
    if isinstance(data, dict):
        return {key: _masked_data(value, redactor) for key, value in data.items()}
    if type(data) in (list, tuple):
        return type(data)(_masked_data(item, redactor) for item in data)
    return data


def report_usage_error(exc: UsageError, args: List[str]) -> NoReturn:
    """Report a UsageError raised outside `run` (a command looking for its project first) as
    `run` reports one: an error line, or the envelope with --json; exit 2."""
    problem = Problem(ERROR, exc.code, str(exc), hint=exc.hint, next=exc.next)
    if JSON_FLAG in args:
        command = " ".join(itertools.takewhile(lambda arg: not arg.startswith("-"), args))
        typer.echo(json.dumps(envelope(command, None, [problem]), indent=2, default=str))
    else:
        echo(problems_view([problem]), Redactor(), err=True)
    raise SystemExit(EXIT_USAGE)


JSON_FLAG = "--json"
JSON_OPTION_HELP = "Write one JSON document (the facts envelope) to stdout instead of text."
DIR_OPTION_HELP = "Project directory, or any directory inside it (defaults to the current directory)."
ENV_NAMES_FILE_HELP = (
    "File listing the environment variable names the project's runtime will have (one per line; "
    "NAME=value lines are read as NAME, NAME= lines as not set). Default: the process environment plus the "
    "project's .env; an empty value is not set."
)

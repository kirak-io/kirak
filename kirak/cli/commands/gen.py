# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
kirak gen -- files generated from the project.

    kirak gen types [--lang ts] [--out FILE] [--check] [--no-register] [--json]    types for a client of the app's API
"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import typer

from kirak.cli import output
from kirak.cli.project import BAD_ARGUMENT, developer_redactor, require_project_root
from kirak.core.problems import ERROR, CommandError, Problem, UsageError
from kirak.docs.typescript import GENERATED_BY, typescript

app = typer.Typer(help="Files generated from the project, such as client types.", no_args_is_help=True)

TYPES_STALE = "types_stale"
DEFAULT_LANGUAGE = "ts"
WRITERS: Dict[str, Callable[[Dict[str, Any], bool], str]] = {DEFAULT_LANGUAGE: typescript}

# -I keeps the project's own files from shadowing a module; the command's own module path is
# passed on, so the process finds the same Kirak (-I alone also drops a user install).
_DESCRIBE = ("import json, sys; sys.path[:] = json.loads(sys.argv[2]); "
             "from kirak.cli.commands.gen import print_description; print_description(sys.argv[1])")


@app.callback()
def _group() -> None:
    # Typer runs a lone command without its name; with a callback it stays `kirak gen types`.
    pass


def print_description(root: str) -> None:
    """Print the client description of the project, or why there is none, as JSON (see _description)."""
    from kirak.docs.offline import describe_client

    try:
        answer = {"description": describe_client(root)}
    except Exception as exc:  # reported by the command that started this process
        answer = {"error": f"{type(exc).__name__}: {exc}"}
    print(json.dumps(answer))


def _description(root: Path) -> Dict[str, Any]:
    """The project's client description, read in a process of its own: building the app changes the
    working directory, the environment and logging."""
    path = json.dumps([entry for entry in sys.path if entry])
    done = subprocess.run([sys.executable, "-I", "-c", _DESCRIBE, str(root), path],
                          stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace")
    if done.returncode == 0:
        answer = json.loads(done.stdout)
        if "description" in answer:
            return answer["description"]
        cause = answer["error"]
    else:
        cause = (done.stderr.strip().splitlines() or [f"exit code {done.returncode}"])[-1]
    raise CommandError(output.COMMAND_FAILED, f"The project's API could not be read: {cause}", next="kirak validate")


def _read(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


@dataclass
class ConfiguredTypes:
    name: str  # as kirak.json has it
    path: Path
    register: bool


def configured_types(root: Path) -> Optional[ConfiguredTypes]:
    """The types file kirak.json names ("sdk.types", relative to the project), or None."""
    from kirak.catalog.project import read_manifest

    # A wrong value is reported when the project is read for the types
    sdk = read_manifest(root, []).get("sdk")
    name = sdk.get("types") if isinstance(sdk, dict) else None
    if not name or not isinstance(name, str):
        return None
    return ConfiguredTypes(name, root / name, sdk.get("register") is not False)


def types_facts(language: str, out: Optional[str], check: bool, register: Optional[bool],
                directory: Optional[str]) -> output.Result:
    """Without `out`, the file kirak.json names; with neither, the types are the answer. `register`
    None follows kirak.json for its own file, and is on for any other."""
    if language not in WRITERS:
        raise UsageError(BAD_ARGUMENT, f"Unknown --lang '{language}'. Choose one of: {', '.join(WRITERS)}")
    root = require_project_root(directory)
    configured = configured_types(root) if out is None else None
    if configured is not None:
        out = configured.name
    if check and out is None:
        raise UsageError(BAD_ARGUMENT, "--check compares a file with the project: name it with --out FILE, "
                                       "or as sdk.types in kirak.json.")
    if register is None:
        register = configured.register if configured is not None else True
    text = WRITERS[language](_description(root), register)
    data = {"language": language, "file": out, "up_to_date": None, "written": False, "content": None}
    if out is None:
        return {**data, "content": text}, []

    path = configured.path if configured is not None else Path(out)
    current = _read(path)
    # Written without the developer naming it on the command line, so a wrong path must not cost a file
    if configured is not None and current and not current.startswith(GENERATED_BY):
        raise UsageError(BAD_ARGUMENT, f"sdk.types in kirak.json names {out}, which `kirak gen types` did not write. "
                                       "Name another file, or delete that one.")
    data["up_to_date"] = current == text
    if data["up_to_date"]:
        return data, []
    if check:
        state = "does not exist" if current is None else "does not match the project"
        return data, [Problem(ERROR, TYPES_STALE, f"{out} {state}.",
                              hint="Run the same command without --check to write it.")]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return {**data, "up_to_date": True, "written": True}, []


def _render(data: Dict[str, Any]) -> Any:
    if data["content"] is not None:
        return data["content"].rstrip("\n")
    if data["written"]:
        return output.ok(f"Wrote {data['file']}")
    return output.ok(f"{data['file']} is up to date.") if data["up_to_date"] else ""


@app.command("types")
def types_command(
    language: str = typer.Option(DEFAULT_LANGUAGE, "--lang", help=f"Language to write: {', '.join(WRITERS)}."),
    out: Optional[str] = typer.Option(None, "--out", "-o", help="File to write. Default: sdk.types in kirak.json, else print the types to stdout."),
    check: bool = typer.Option(False, "--check", help="Write nothing; exit 1 when the file is missing or stale."),
    register: Optional[bool] = typer.Option(
        None, "--register/--no-register", show_default=False,
        help="Type every client of the `kirak` npm package (default). Turn off for a second backend."),
    as_json: bool = typer.Option(False, "--json", help=output.JSON_OPTION_HELP),
    directory: Optional[str] = typer.Option(None, "--dir", "-d", help=output.DIR_OPTION_HELP),
) -> None:
    """Write types for a client of the app's API: its models, CRUD operations, module routes and custom routes."""
    output.run("gen types", as_json, lambda: types_facts(language, out, check, register, directory), _render,
               lambda: developer_redactor(Path(directory) if directory else None))

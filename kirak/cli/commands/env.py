# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
kirak env -- the environment variables a project needs, and whether each is set.

Names only: values are never read into the output. By default "set" means present with a
non-empty value in the process environment or the project's .env; --env-names-file checks
against the names a target runtime will have (e.g. the ones Kirak Studio stores for the project).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

import typer

from kirak.catalog.env import ENV_MISSING, env_requirements
from kirak.cli import output
from kirak.cli.project import (
    developer_redactor,
    read_env_names_file,
    require_project_root,
    set_env_names,
)
from kirak.core.problems import Problem

env_app = typer.Typer(name="env", invoke_without_command=True)


_YES = "yes"
_NO = "no"
_MISSING_HINT = "Set them in the project's .env or the environment; `kirak env push` sends them to Studio."


def _table(variables: List[Dict[str, Any]]) -> Any:
    from rich.table import Table
    from rich.text import Text

    table = Table(box=None, pad_edge=False, header_style="bold")
    for header in ("VARIABLE", "SET", "REQUIRED"):
        table.add_column(header, no_wrap=True)
    table.add_column("NEEDED BY")
    for v in variables:
        name = v["name"] + (f" (or {', '.join(v['alternatives'])})" if v["alternatives"] else "")
        if v["set"]:
            set_cell = Text(_YES, style="green")
        else:
            set_cell = Text(_NO, style="red" if v["required"] else "dim")
        needed_by = Text(v["needed_by"])
        if v["where"]:
            needed_by.append(f"\n{v['label']}: {v['where']}", style="dim")
        table.add_row(name, set_cell, _YES if v["required"] else _NO, needed_by)
    return table


def _summary(variables: List[Dict[str, Any]]) -> Any:
    missing = [v["name"] for v in variables if v["required"] and not v["set"]]
    if not missing:
        return output.ok("Every required variable is set.")
    count = "1 required variable is" if len(missing) == 1 else f"{len(missing)} required variables are"
    return output.error(f"{count} not set: {', '.join(missing)}", _MISSING_HINT)


def _render(variables: List[Dict[str, Any]]) -> Any:
    from rich.console import Group
    from rich.text import Text

    return Group(_table(variables), Text(""), _summary(variables))


def _problems(problems: List[Problem]) -> Any:
    """The problems the summary does not already name; --json keeps every one."""
    return output.problems_view([p for p in problems if p.code != ENV_MISSING])


def env_facts(directory: Optional[str] = None, env_names_file: Optional[str] = None) -> output.Result:
    """What `kirak env` reports; shared with the dev MCP server."""
    root = require_project_root(directory)
    names = read_env_names_file(env_names_file) if env_names_file else set_env_names(root)
    return env_requirements(root, env_names=names)


def env_command(
    as_json: bool = typer.Option(False, "--json", help=output.JSON_OPTION_HELP),
    directory: Optional[str] = typer.Option(None, "--dir", "-d", help=output.DIR_OPTION_HELP),
    env_names_file: Optional[str] = typer.Option(None, "--env-names-file", help=output.ENV_NAMES_FILE_HELP),
) -> None:
    """List the environment variables the project needs and whether each is set (never values)."""
    output.run("env", as_json, lambda: env_facts(directory, env_names_file), _render,
               lambda: developer_redactor(Path(directory) if directory else None), _problems)


@env_app.callback()
def _env_callback(
    ctx: typer.Context,
    as_json: bool = typer.Option(False, "--json", help=output.JSON_OPTION_HELP),
    directory: Optional[str] = typer.Option(None, "--dir", "-d", help=output.DIR_OPTION_HELP),
    env_names_file: Optional[str] = typer.Option(None, "--env-names-file", help=output.ENV_NAMES_FILE_HELP),
) -> None:
    """List the environment variables the project needs and whether each is set (never values)."""
    if ctx.invoked_subcommand is not None:
        return
    output.run("env", as_json, lambda: env_facts(directory, env_names_file), _render,
               lambda: developer_redactor(Path(directory) if directory else None), _problems)

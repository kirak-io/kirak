# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
kirak migration-table / migration-pending -- migrations for hosted deploys, as JSON.

A deploy target (Kirak Studio) reads a tenant's pending migration files with the toolchain's Kirak,
not its own, so the rules always match the Kirak the tenant runs. The target keeps the database
access; these commands read no database and write nothing.

    kirak migration-table --dialect postgresql --json
        data: {"sql": CREATE TABLE IF NOT EXISTS kirak_migrations}

    echo '{"dialect": "postgresql", "applied": {"20261201120000": "<checksum>", ...}}' \
        | kirak migration-pending --project DIR --json
        data: {"pending": [{"version", "name", "checksum", "statements", "drops"}], "out_of_order"}
        exit 1 with the problems kirak/cli/pending.py lists; apply nothing then
        an older version on a newer database adds "baseline": the newer version's models_snapshot.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import typer

from kirak.cli import output
from kirak.cli.runner import tracking_table_sql
from kirak.cli.project import NOT_A_PROJECT, developer_redactor
from kirak.core.manifest import DEFAULT_MANIFEST_FILENAME
from kirak.core.problems import UsageError

BAD_ARGUMENT = "bad_argument"
DIALECTS = ("mysql", "postgresql", "sqlite")


def _dialect(value: Any) -> str:
    if value not in DIALECTS:
        raise UsageError(BAD_ARGUMENT, f"dialect must be one of: {', '.join(DIALECTS)} (got {value!r})")
    return value


def _input() -> Dict[str, Any]:
    try:
        request = json.loads(sys.stdin.read())
    except ValueError as exc:
        raise UsageError(BAD_ARGUMENT, f"stdin is not valid JSON: {exc}") from exc
    if not isinstance(request, dict):
        raise UsageError(BAD_ARGUMENT, "stdin must be a JSON object")
    return request


def migration_table_facts(dialect: str) -> output.Result:
    return {"sql": tracking_table_sql(_dialect(dialect))}, []


def _applied(value: Any) -> Dict[str, str]:
    if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
        raise UsageError(BAD_ARGUMENT, "applied must be an object of version -> checksum strings")
    return value


def _baseline(value: Any) -> Optional[Dict[str, Any]]:
    if value is None:
        return None
    if not isinstance(value, dict) or not all(isinstance(model, dict) for model in value.values()):
        raise UsageError(BAD_ARGUMENT, "baseline must be a models_snapshot.json: an object of model name -> model")
    return value


def migration_pending_facts(project: str) -> output.Result:
    # Imported here: it loads the db commands, which only this command needs.
    from kirak.cli.pending import pending_facts

    request = _input()
    dialect = _dialect(request.get("dialect"))
    applied = _applied(request.get("applied", {}))
    baseline = _baseline(request.get("baseline"))
    # The folder itself, not a project above it: a deploy names the bundle it checks.
    root = Path(project)
    if not (root / DEFAULT_MANIFEST_FILENAME).is_file():
        raise UsageError(NOT_A_PROJECT, f"{root.resolve()} has no {DEFAULT_MANIFEST_FILENAME}: "
                                        "--project takes the root folder of the project.")
    return pending_facts(root, dialect, applied, baseline)


def migration_table_command(
    dialect: str = typer.Option(..., help="mysql, postgresql or sqlite"),
    as_json: bool = typer.Option(False, "--json", help=output.JSON_OPTION_HELP),
) -> None:
    """The CREATE TABLE of kirak_migrations for a dialect."""
    output.run("migration-table", as_json, lambda: migration_table_facts(dialect), _render_table,
               lambda: developer_redactor(None))


def migration_pending_command(
    project: str = typer.Option(".", "--project", help="The project's root folder (the one with kirak.json)"),
    as_json: bool = typer.Option(False, "--json", help=output.JSON_OPTION_HELP),
) -> None:
    """The migration files a database has not applied, from a JSON request on stdin (see the module docstring)."""
    output.run("migration-pending", as_json, lambda: migration_pending_facts(project), _render_pending,
               lambda: developer_redactor(None))


def _render_table(data: Dict[str, Any]) -> str:
    return data["sql"]


def _render_pending(data: Dict[str, Any]) -> str:
    if not data["pending"]:
        return "No pending migrations."
    lines = [f"{entry['name']} ({len(entry['statements'])} statements)" for entry in data["pending"]]
    if data["out_of_order"]:
        lines.append(f"Older than the newest applied migration: {', '.join(data['out_of_order'])}")
    return "\n".join(lines)


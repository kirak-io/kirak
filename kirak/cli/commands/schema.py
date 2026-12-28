# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
kirak schema -- export the JSON Schemas of Kirak's config files.

Writes them to <project>/.kirak/ so editors (via "$schema") and coding agents
read the schema of the installed Kirak version instead of a copy.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, List, Optional

import typer

from kirak.__version__ import __version__
from kirak.cli import output
from kirak.core.redact import Redactor
from kirak.schemas import EXPORT_DIR, SCHEMA_NAMES, export_schema, file_name


def _render(name: str) -> str:
    return json.dumps(export_schema(name, __version__), indent=2) + "\n"


def _echo(content: Any, err: bool = False) -> None:
    # Only schema and file names are printed: no secret to mask.
    output.echo(content, Redactor(), err=err)


def write_schemas(project_root: Path) -> List[Path]:
    """Write every schema to <project_root>/.kirak/, stamped with the installed Kirak version."""
    target = project_root / EXPORT_DIR
    target.mkdir(parents=True, exist_ok=True)
    written = []
    for name in SCHEMA_NAMES:
        path = target / file_name(name)
        path.write_text(_render(name), encoding="utf-8")
        written.append(path)
    return written


def schema_command(
    print_name: Optional[str] = typer.Option(
        None,
        "--print",
        help=f"Print one schema to stdout instead of writing files: {', '.join(SCHEMA_NAMES)}",
    ),
    directory: Optional[str] = typer.Option(
        None, "--dir", "-d", help="Project root to write .kirak/ into (defaults to current directory)"
    ),
) -> None:
    """Export JSON Schemas for all Kirak config files (models, kirak.json, agents, mcp and tools) to .kirak/."""
    if print_name is not None:
        if print_name not in SCHEMA_NAMES:
            _echo(output.error(f"Unknown schema '{print_name}'. Choose one of: {', '.join(SCHEMA_NAMES)}"), err=True)
            raise typer.Exit(code=output.EXIT_USAGE)
        typer.echo(_render(print_name), nl=False)
        return

    root = Path(directory) if directory else Path.cwd()
    written = write_schemas(root)
    _echo(output.ok(f"Wrote {len(written)} JSON Schemas to {root / EXPORT_DIR}"))

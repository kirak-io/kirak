# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, List, Optional

import typer

from kirak.cli import output
from kirak.cli.project import require_project_root
from kirak.core.formatting import check_file, format_file
from kirak.core.redact import Redactor


def _collect_targets(root: Path) -> List[Path]:
    candidates: List[Path] = [root / "kirak.json", root / "models.json"]
    for subdir in ("models", "agents", "mcp"):
        d = root / subdir
        if d.is_dir():
            candidates.extend(sorted(d.glob("*.json")))
    return [p for p in candidates if p.exists()]


def _count(count: int) -> str:
    return "1 file" if count == 1 else f"{count} files"


def _echo(content: Any, err: bool = False) -> None:
    # Only file names are printed: no secret to mask.
    output.echo(content, Redactor(), err=err)


def _parse_error(path: Path, root: Path, exc: json.JSONDecodeError) -> None:
    _echo(output.error(f"{path.relative_to(root)}: {exc}"), err=True)


def fmt_command(
    check: bool = typer.Option(False, "--check", help="Check formatting without modifying files."),
    directory: Optional[str] = typer.Option(None, "--dir", help=output.DIR_OPTION_HELP),
) -> None:
    """Format kirak.json, models/*.json, agents/*.json and mcp/*.json canonically."""
    root = require_project_root(directory)
    targets = _collect_targets(root)

    if check:
        unformatted = []
        error = False
        for path in targets:
            try:
                if not check_file(path):
                    unformatted.append(str(path.relative_to(root)))
            except json.JSONDecodeError as exc:
                _parse_error(path, root, exc)
                error = True
        if unformatted:
            _echo(output.error(f"{_count(len(unformatted))} not canonically formatted:", *unformatted,
                               "Run `kirak fmt` to format them."), err=True)
        if unformatted or error:
            raise typer.Exit(1)
        _echo(output.ok(f"{_count(len(targets))} canonically formatted."))
        return

    changed = 0
    error = False
    for path in targets:
        try:
            if format_file(path):
                changed += 1
                typer.echo(str(path.relative_to(root)))
        except json.JSONDecodeError as exc:
            _parse_error(path, root, exc)
            error = True
    if error:
        raise typer.Exit(1)
    if changed:
        _echo(output.ok(f"Formatted {_count(changed)}."))
    else:
        _echo(output.ok(f"{_count(len(targets))} already canonically formatted."))

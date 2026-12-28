# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
kirak info -- what an agent (or a person) needs to orient itself in a project.

Reads only the project's files: no database access, no project code imported.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import typer

from kirak.__version__ import __version__
from kirak.cli import output
from kirak.cli.project import developer_redactor, require_project_root
from kirak.catalog.project import project_info


NONE = "none"


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def _models(models: Dict[str, Any]) -> str:
    if not models["layout"]:
        return NONE
    names = models["names"]
    text = f"{_plural(len(names), 'model')} in {models['path']}"
    return f"{text}: {', '.join(names)}" if names else text


def _migrations(migrations: Dict[str, Any]) -> str:
    text = _plural(migrations["files"], "file")
    return text if migrations["snapshot"] else f"{text}, no snapshot"


def _rows(data: Dict[str, Any]) -> List[Tuple[str, str]]:
    manifest = data["manifest"] + (" + kirak.local.json" if data["local_override"] else "")
    schemas = "exported to .kirak/" if data["schemas"]["exported"] else "not exported (run `kirak schema`)"
    return [
        ("Project", data["project_root"]),
        ("Manifest", manifest),
        ("Modules", ", ".join(data["modules"]) or NONE),
        ("Models", _models(data["models"])),
        ("Agents", ", ".join(data["agents"]) or NONE),
        ("MCP", ", ".join(s["path"] for s in data["mcp_servers"]) or NONE),
        ("Migrations", _migrations(data["migrations"])),
        ("Schemas", schemas),
    ]


def _render(data: Dict[str, Any]) -> Any:
    from rich.console import Group
    from rich.table import Table
    from rich.text import Text

    table = Table.grid(padding=(0, 1))
    table.add_column(no_wrap=True)
    table.add_column()
    for key, value in _rows(data):
        table.add_row(f"{key}:", Text(value, style="dim" if value == NONE else ""))
    return Group(Text(f"Kirak {data['kirak_version']}"), table)


def info_facts(directory: Optional[str] = None) -> output.Result:
    """What `kirak info` reports (data, problems); shared with the dev MCP server."""
    return project_info(require_project_root(directory), __version__)


def info_command(
    as_json: bool = typer.Option(False, "--json", help=output.JSON_OPTION_HELP),
    directory: Optional[str] = typer.Option(None, "--dir", "-d", help=output.DIR_OPTION_HELP),
) -> None:
    """Show the project's Kirak version, modules, models, agents, MCP servers and migrations."""
    start = Path(directory) if directory else None
    output.run(
        "info",
        as_json,
        lambda: info_facts(directory),
        _render,
        lambda: developer_redactor(start),
    )

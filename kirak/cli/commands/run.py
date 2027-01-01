# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""kirak run -- serve the project with uvicorn, in place of typing the uvicorn command."""
from __future__ import annotations

import asyncio
import importlib.util
import os
from pathlib import Path
from typing import Optional

import typer

from kirak.cli import output, types_refresh, update_notice
from kirak.cli.project import require_project_root
from kirak.core.problems import UsageError
from kirak.core.redact import Redactor

DEFAULT_APP = "main:app"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
PORT_ENV = "PORT"
UVICORN_INSTALL = 'pip install "uvicorn[standard]"'
DEFAULT_DOCS_PATH = "/docs"
# A database that does not answer must not hold up the start: the app reports it itself.
MIGRATION_CHECK_SECONDS = 5

# Written while the app runs (logs, the metrics store, exported schemas) or not project code:
# a change there must not restart the server.
RELOAD_EXCLUDES = ["logs/*", "var/*", ".kirak/*", ".venv/*", "venv/*", "migrations/*", "*.log"]


def _default_port() -> int:
    raw = os.environ.get(PORT_ENV)
    if not raw:
        return DEFAULT_PORT
    try:
        return int(raw)
    except ValueError:
        raise UsageError("invalid_port", f"{PORT_ENV}={raw!r} is not a port number.")


def _check_app_file(root: Path, app: str) -> None:
    module = app.split(":", 1)[0]
    path = root / (module.replace(".", "/") + ".py")
    if not path.is_file():
        raise UsageError("app_not_found", f"{path.name} not found in {root}: --app {app} names a module the project does not have.")


def _docs_path(root: Path) -> Optional[str]:
    """GET path of the app's /docs page (kirak.json "docs"), or None when it is off."""
    from kirak.catalog.project import read_manifest

    # Problems in kirak.json are not this banner's to report: the app reports them as it starts.
    manifest = read_manifest(root, [])
    docs = manifest.get("docs") if isinstance(manifest.get("docs"), dict) else {}
    if docs.get("enabled") is False:
        return None
    return str(docs.get("path") or DEFAULT_DOCS_PATH)


def _print_banner(root: Path, host: str, port: int) -> None:
    from rich.text import Text

    url = f"http://{host}:{port}"
    docs_path = _docs_path(root)
    text = f"Serving {url}" + (f"  (docs: {url}{docs_path})" if docs_path else "")
    output.echo(Text(text, style="dim"), Redactor(), err=True)


def _warn(text: str, *details: str) -> None:
    from kirak.cli.project import developer_redactor

    output.echo(output.warn(text, *details), developer_redactor(), err=True)


def _warn_unmigrated(root: Path) -> None:
    from kirak.cli.migration_diff import _check_facts

    try:
        _, problems = _check_facts(root)
    except Exception as exc:
        _warn(f"The models were not checked for changes without a migration: {exc}")
        return
    for problem in problems:
        _warn(problem.message, problem.hint)


def _warn_pending(root: Path) -> None:
    from kirak.cli.runner import pending_files

    migrations_dir = root / "migrations"
    if not migrations_dir.is_dir():
        return
    try:
        pending = asyncio.run(asyncio.wait_for(pending_files(migrations_dir), MIGRATION_CHECK_SECONDS))
    except Exception as exc:
        _warn(f"The database was not checked for pending migrations: {str(exc) or type(exc).__name__}")
        return
    if pending:
        _warn(f"The database has not applied: {', '.join(pending)}.", "Run `kirak db migrate`, or `kirak run --migrate`.")


def _check_migrations(root: Path, migrate: bool) -> None:
    """Say what the database is missing before the app fails on it; --migrate applies the pending files. A
    migration is never generated here: its file holds choices (drops, renames) only the developer makes."""
    from kirak.cli.commands.db import db_migrate

    environ = dict(os.environ)
    try:
        _warn_unmigrated(root)
        if migrate:
            db_migrate()
        else:
            _warn_pending(root)
    finally:
        # Reading the database settings loaded .env: a reload must read the edited file, not inherit these
        os.environ.clear()
        os.environ.update(environ)


def run_command(
    host: str = typer.Option(DEFAULT_HOST, "--host", help="Address to listen on; 0.0.0.0 to accept connections from other machines."),
    port: Optional[int] = typer.Option(None, "--port", "-p", help=f"Port to listen on (default: ${PORT_ENV}, else {DEFAULT_PORT})."),
    reload: bool = typer.Option(True, "--reload/--no-reload", help="Restart when a project file changes (default on; off with --workers)."),
    workers: Optional[int] = typer.Option(None, "--workers", "-w", min=1, help="Number of worker processes; turns reload off."),
    app: str = typer.Option(DEFAULT_APP, "--app", help="The ASGI app as module:attribute."),
    migrate: bool = typer.Option(False, "--migrate", help="Apply the pending migration files before serving (as `kirak db migrate`)."),
    directory: Optional[str] = typer.Option(None, "--dir", help=output.DIR_OPTION_HELP),
) -> None:
    """Serve the project with uvicorn (local development: reload on, 127.0.0.1:8000)."""
    # A UsageError here is reported by the kirak command group: an error block, exit 2.
    root = require_project_root(directory)
    _check_app_file(root, app)
    port = port if port is not None else _default_port()
    if importlib.util.find_spec("uvicorn") is None:
        output.echo(output.error("uvicorn is not installed.", f"Install it with: {UVICORN_INSTALL}"), Redactor(), err=True)
        raise typer.Exit(code=output.EXIT_USAGE)

    import uvicorn

    # The app's own files (.env, logs/, models/) are read relative to the working directory
    os.chdir(root)
    reload = reload and not workers
    _check_migrations(root, migrate)
    # Before serving: a notice printed when the server stops would be missed
    update_notice.show_notice()
    _print_banner(root, host, port)
    if reload:  # local development only: a server has no frontend to write to
        types_refresh.start(root)
    uvicorn.run(
        app,
        host=host,
        port=port,
        reload=reload,
        reload_dirs=[str(root)] if reload else None,
        reload_excludes=RELOAD_EXCLUDES if reload else None,
        workers=workers,
        app_dir=str(root),
    )

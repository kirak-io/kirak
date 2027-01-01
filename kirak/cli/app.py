# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The kirak command (typer). Imported by kirak.cli only when the command runs."""

from __future__ import annotations

import importlib
import sys
from typing import Any, List, Optional, Set

import typer
from typer.core import TyperGroup

from kirak.__version__ import __version__
from kirak.catalog.specs.core import NEW_PROJECT_DATABASE_TYPE
from kirak.cli import output
from kirak.core.problems import UsageError


class _KirakGroup(TyperGroup):
    """Many commands look for their project before output.run; a UsageError they raise there
    (not a project) is reported, never a traceback."""

    def main(self, args: Optional[List[str]] = None, *rest: Any, **named: Any) -> Any:
        given = list(sys.argv[1:] if args is None else args)
        try:
            return super().main(given, *rest, **named)
        except UsageError as exc:
            output.report_usage_error(exc, given)

    def list_commands(self, ctx: Any) -> List[str]:
        """In `_COMMANDS` order: help shows the panels in the order of their first command, and
        Typer would list every typer sub-app after the plain commands."""
        order = ["new", *_COMMANDS]
        return sorted(super().list_commands(ctx),
                      key=lambda name: order.index(name) if name in order else len(order))


_app = typer.Typer(
    cls=_KirakGroup,
    name="kirak",
    help=(
        f"kirak {__version__}"
        "\n\nKirak - the open-source runtime for rapid API development. Declare your data model, "
        "access rules and auth in models.json and kirak.json, and Kirak serves the full REST API."
        "\n\n[dim]Built on FastAPI.[/dim]"
        "\n\nThis CLI creates projects, reports facts about them (add --json for JSON), "
        "validates their config files and manages database migrations."
    ),
    no_args_is_help=True,
)


def _print_version(value: bool) -> None:
    if value:
        typer.echo(f"kirak {__version__}")
        raise typer.Exit()


@_app.callback()
def _options(
    version: bool = typer.Option(
        False, "--version", "-V", callback=_print_version, is_eager=True,
        help="Show the installed Kirak version and exit.",
    ),
) -> None:
    pass


# Help panels, in the order `kirak --help` shows them.
_START = "Start"
_DATABASE = "Database"
_DEPLOY = "Deploy"
_PROJECT_CONFIG = "Project config"
_ADVANCED = "Advanced"


@_app.command("new", rich_help_panel=_START, short_help="Create a new project.")
def new_project(
    project_name: Optional[str] = typer.Argument(None, help="Name of the new project (with --here: defaults to the directory name)"),
    directory: Optional[str] = typer.Option(
        None, "--dir", "-d", help="Parent directory (defaults to current directory); with --here, the project directory"
    ),
    here: bool = typer.Option(False, "--here", help="Create the project in the current directory (or --dir) instead of a new one; existing files are kept"),
    database: str = typer.Option(NEW_PROJECT_DATABASE_TYPE, "--database", help="Database engine, sqlite, postgres or mysql: sets kirak.json \"database\" and the driver in pyproject.toml"),
) -> None:
    """Create a new Kirak project: kirak.json, a sample model, src/, migrations/ and AGENTS.md."""
    from kirak.cli.commands.new import scaffold_project

    scaffold_project(project_name, directory, here, database)


# Each command's module, imported only when that command runs: `kirak validate` must not load
# the deploy, db and mcp commands (and what they import) to check a project. Its help panel and
# one-line help live here too, so `kirak --help` needs no command's module to group them.
# Within a panel, `kirak --help` lists the commands in this order.
_TYPER = "typer"
_COMMAND = "command"
_ENV = "env"
_COMMANDS = {
    "run": ("kirak.cli.commands.run", "run_command", _COMMAND, _START,
            "Serve the project locally, reloading on changes."),
    "info": ("kirak.cli.commands.info", "info_command", _COMMAND, _START,
             "Show the project's version, modules, models and agents."),
    "validate": ("kirak.cli.commands.validate", "validate_command", _COMMAND, _START,
                 "Check the project's config files, all problems at once."),
    "db": ("kirak.cli.commands.db", "app", _TYPER, _DATABASE,
           "Database migrations: makemigrations, migrate, status, reset."),
    "login": ("kirak.cli.commands.login", "login_command", _COMMAND, _DEPLOY,
              "Log in to Kirak Studio."),
    "deploy": ("kirak.cli.commands.deploy", "deploy_app", _TYPER, _DEPLOY,
               "Deploy the project to a live public endpoint."),
    "logs": ("kirak.cli.commands.logs", "logs_command", _COMMAND, _DEPLOY,
             "Show a deployment's result, or the running app's logs."),
    "instance-type": ("kirak.cli.commands.instance_type", "instance_type_command", _COMMAND,
                      _DEPLOY, "Show or switch a paid instance's type."),
    "logout": ("kirak.cli.commands.login", "logout_command", _COMMAND, _DEPLOY,
               "Log out of Kirak Studio."),
    _ENV: ("kirak.cli.commands.env", "env_app", _TYPER, _PROJECT_CONFIG,
           "List the environment variables the project needs."),
    "modules": ("kirak.cli.commands.catalog", "modules_command", _COMMAND, _PROJECT_CONFIG,
                "List Kirak's modules, or show one."),
    "providers": ("kirak.cli.commands.catalog", "providers_command", _COMMAND, _PROJECT_CONFIG,
                  "List a module's providers, or show one."),
    "integrations": ("kirak.cli.commands.integrations", "app", _TYPER, _PROJECT_CONFIG,
                     "List and check the integration instances."),
    "mcp": ("kirak.cli.commands.mcp", "app", _TYPER, _PROJECT_CONFIG,
            "Inspect the app's own MCP servers."),
    "schema": ("kirak.cli.commands.schema", "schema_command", _COMMAND, _PROJECT_CONFIG,
               "Export the config files' JSON Schemas to .kirak/."),
    "gen": ("kirak.cli.commands.gen", "app", _TYPER, _PROJECT_CONFIG,
            "Generate files from the project, such as client types."),
    "fmt": ("kirak.cli.commands.fmt", "fmt_command", _COMMAND, _PROJECT_CONFIG,
            "Format the config files."),
    "upgrade": ("kirak.cli.commands.upgrade", "upgrade_app", _TYPER, _PROJECT_CONFIG,
                "Move the project's files to the installed Kirak version."),
    "catalog": ("kirak.cli.commands.catalog", "catalog_command", _COMMAND, _ADVANCED,
                "Every module and provider fact as one document."),
    "migration-table": ("kirak.cli.commands.migration", "migration_table_command", _COMMAND,
                        _ADVANCED, "The kirak_migrations CREATE TABLE for a dialect."),
    "migration-pending": ("kirak.cli.commands.migration", "migration_pending_command", _COMMAND,
                          _ADVANCED, "The migration files a database has not applied, from stdin."),
    "dev": ("kirak.cli.commands.dev", "app", _TYPER, _ADVANCED,
            "Tools for coding agents (dev MCP server)."),
}
_added: Set[str] = set()


def _add(name: str) -> None:
    if name in _added:
        return
    module, attribute, kind, panel, short_help = _COMMANDS[name]
    target = getattr(importlib.import_module(module), attribute)
    if name == _ENV:
        from kirak.cli.commands.env_push import env_push_command
        target.command("push")(env_push_command)
    if kind == _TYPER:
        _app.add_typer(target, name=name, rich_help_panel=panel, short_help=short_help)
    else:
        _app.command(name, rich_help_panel=panel, short_help=short_help)(target)
    _added.add(name)


def _requested(args: List[str]) -> List[str]:
    """The command these arguments run, none for the version, or every command (help, a typo, no command)."""
    if args in (["--version"], ["-V"]):
        return []
    name = next((arg for arg in args if not arg.startswith("-")), None)
    return [name] if name in _COMMANDS else list(_COMMANDS)


def full_app() -> typer.Typer:
    """The CLI with every command, for tests, docs and `python -m kirak`."""
    for name in _COMMANDS:
        _add(name)
    return _app


def main() -> None:
    from kirak.cli import update_notice

    for name in _requested(sys.argv[1:]):
        _add(name)
    update_notice.start_refresh()
    try:
        _app()
    finally:
        # --json writes one document and no text: its envelope carries `update_available`
        if output.JSON_FLAG not in sys.argv[1:]:
            update_notice.show_notice()

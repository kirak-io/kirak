# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Kirak CLI - project scaffolding, facts, validation and database migrations.

Commands:
  kirak new <name>           Scaffold a new Kirak project
  kirak info [--json]        Show the project's version, modules, models and agents
  kirak modules [NAME]       List modules, or show one in full
  kirak providers MODULE [TYPE]  List a module's providers, or show one in full
  kirak catalog              Every module/provider fact as one document (--json)
  kirak run                  Serve the project with uvicorn (reload on, 127.0.0.1:8000)
  kirak env                  Environment variables the project needs, and whether each is set
  kirak validate [KIND]      Check models, kirak.json, agent and mcp files (all problems at once);
                             --code also reads hooks, imports and routes in the Python files
  kirak schema               Export config-file JSON Schemas to .kirak/
  kirak gen types            TypeScript types of the models and routes, for a client of the API
  kirak db makemigrations    Generate a migration from model changes (the first one creates every table)
  kirak db diff --against DIR  Compare the models with another project's; list the changes that drop data
  kirak db migrate           Apply all pending migrations
  kirak db status [--json]   Show migration status
  kirak db reset --force     Drop all tables (dev only)
  kirak dev mcp              Dev MCP server for coding agents (stdio)
  kirak mcp inspect NAME     One MCP server's tools as a client sees them, and client config
  kirak integrations list    The integration instances, their secrets set or not (--json)
  kirak integrations check NAME  An instance's client credentials, checked live (--json)
"""

from __future__ import annotations

from typing import Any

# The command needs typer, which is not installed on Pyodide: loading
# it only when it runs keeps kirak.cli.ddl and diff importable there.


def __getattr__(name: str) -> Any:
    if name == "_app":
        from kirak.cli.app import full_app
        return full_app()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def main() -> None:
    from kirak.cli.app import main as run
    run()
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
kirak modules / kirak providers / kirak catalog -- facts from kirak.catalog.

They work anywhere: outside a project they describe what the installed Kirak offers;
inside one (or with --dir) they also say what the project enables and configures.
--extras names the pip extras of the runtime the project will run on (e.g. a Docker
image), instead of checking what this Python can import.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import typer

from kirak import catalog
from kirak.cli import output
from kirak.cli.project import (
    set_env_names,
    developer_redactor,
    find_project_root,
    read_env_names_file,
    require_project_root,
)

EXTRAS_OPTION_HELP = (
    "Comma-separated pip extras of the target runtime (e.g. all-payments,storage); "
    "decides 'installed' instead of this Python's packages."
)


def _root(directory: Optional[str]) -> Optional[Path]:
    # An explicit --dir must be a project; otherwise the project is optional.
    return require_project_root(directory) if directory else find_project_root()


def _extras(extras: Optional[str]) -> Optional[List[str]]:
    if extras is None:
        return None
    return [e.strip() for e in extras.split(",") if e.strip()]


def _redactor(directory: Optional[str]):
    return lambda: developer_redactor(Path(directory) if directory else None)


def _yes(value: bool) -> str:
    return "yes" if value else "no"


def _enabled(data: Dict[str, Any]) -> str:
    return _yes(data["enabled"]) if "enabled" in data else "-"


def _providers_label(m: Dict[str, Any]) -> str:
    total = m.get("providers_total", 0)
    if total == 0:
        return "-"
    return f"{m.get('providers_installed', 0)}/{total}"


# ---------------------------------------------------------------------------
# Text rendering
# ---------------------------------------------------------------------------

def _table(headers: List[str], rows: List[List[str]]) -> Any:
    """Columns that never wrap, and a last one (the summary) that wraps on a terminal."""
    from rich.table import Table

    table = Table(box=None, pad_edge=False, header_style="bold")
    for header in headers[:-1]:
        table.add_column(header, no_wrap=True)
    table.add_column(headers[-1])
    for row in rows:
        table.add_row(*row)
    return table


def _render_modules(rows: List[Dict[str, Any]]) -> Any:
    return _table(
        ["MODULE", "INSTALLED", "PROVIDERS", "ENABLED", "EXTRA", "SUMMARY"],
        [[m["name"], _yes(m["installed"]), _providers_label(m), _enabled(m), m["pip_extra"] or "-", m["summary"]]
         for m in rows],
    )


def _render_module(m: Dict[str, Any]) -> str:
    lines = [f"{m['name']}: {m['summary']}"]
    lines.append(f"Installed: {_yes(m['installed'])}" + (f"  ({m['install_hint']})" if not m["installed"] else ""))
    total = m.get("providers_total", 0)
    if total > 0:
        installed = m.get("providers_installed", 0)
        if installed == 0:
            lines.append("Providers: no provider installed")
        elif installed < total:
            lines.append(f"Providers: {installed} of {total} installed")
    if "enabled" in m:
        lines.append(f"Enabled:   {_yes(m['enabled'])}")
    if m["manifest_section"]:
        lines.append(f"Settings:  kirak.json \"{m['manifest_section']}\" (`kirak schema --print manifest`)")
    if m["internal_models"]:
        lines.append(f"Models:    {', '.join(m['internal_models'])}")
    for kind in m["provider_kinds"]:
        label = f"Providers ({kind['name']})" if kind["name"] else "Providers"
        types = ", ".join(p["type"] + ("" if p["installed"] else " (not installed)") for p in kind["providers"])
        lines.append(f"{label}: {types}")
        configured = kind.get("configured")
        if configured and configured["instances"]:
            instances = ", ".join(f"{i['name']} ({i['type']})" for i in configured["instances"])
            lines.append(f"  configured: {instances}; default: {configured['default_provider']}")
    if m["hook_events"]:
        lines.append(f"Hooks on '{m['hook_model']}': {', '.join(e['name'] for e in m['hook_events'])}")
    return "\n".join(lines)


def _render_providers(rows: List[Dict[str, Any]]) -> Any:
    headers = ["TYPE", "INSTALLED", "EXTRA", "SUMMARY"]
    cells = [[p["type"], _yes(p["installed"]), p["pip_extra"] or "-", p["summary"]] for p in rows]
    if not any(p["kind"] for p in rows):
        return _table(headers, cells)
    return _table(["KIND"] + headers, [[p["kind"] or "-"] + row for p, row in zip(rows, cells)])


def _render_provider(p: Dict[str, Any]) -> str:
    kind = f" ({p['kind']})" if p["kind"] else ""
    lines = [f"{p['module']}{kind} provider '{p['type']}': {p['summary']}"]
    lines.append(f"Installed:    {_yes(p['installed'])}" + (f"  ({p['install_hint']})" if not p["installed"] else ""))
    if p["capabilities"]:
        lines.append(f"Capabilities: {', '.join(p['capabilities'])}")
    if p["verifies"]:
        lines.append(f"Check:        {p['verifies']}")
    if p["settings"]:
        lines.append("Settings (kirak.json):")
        for s in p["settings"]:
            default = "" if s["default"] is None else f" [default {json.dumps(s['default'])}]"
            required = " (required)" if s["required"] else ""
            lines.append(f"  {s['name']} ({s['type']}){required}{default}: {s['description']}")
    if p["secrets"]:
        lines.append("Secrets (environment):")
        for s in p["secrets"]:
            required = " (required)" if s["required"] else ""
            lines.append(f"  {s['env_var']}{required}: {s['description']}")
    if p.get("example"):
        lines.append("Example kirak.json:")
        lines.append(json.dumps(p["example"], indent=2))
    if p.get("configured_instances"):
        lines.append(f"Configured here as: {', '.join(p['configured_instances'])}")
    return "\n".join(lines)


def _render_catalog(c: Dict[str, Any]) -> Any:
    from rich.console import Group
    from rich.text import Text

    providers = sum(len(k["providers"]) for m in c["modules"] for k in m["provider_kinds"])
    return Group(
        Text(f"Kirak {c['kirak_version']} catalog (format {c['catalog_format']})"),
        Text(f"{len(c['modules'])} modules, {providers} providers, {len(c['social_providers'])} social login "
             f"providers, {len(c['ai_model_providers'])} AI model providers."),
        output.hint("Use --json for the full document, or `kirak modules` / `kirak providers` for parts of it."),
    )


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def modules_facts(name: Optional[str], directory: Optional[str] = None,
                  extras: Optional[List[str]] = None) -> output.Result:
    """What `kirak modules [NAME]` reports; shared with the dev MCP server."""
    root = _root(directory)
    if name is None:
        return catalog.modules(root, extras), []
    return catalog.module(name, root, extras), []


def providers_facts(module: str, provider_type: Optional[str] = None, kind: Optional[str] = None,
                    directory: Optional[str] = None, extras: Optional[List[str]] = None) -> output.Result:
    """What `kirak providers MODULE [TYPE]` reports; shared with the dev MCP server."""
    root = _root(directory)
    if provider_type is None:
        return catalog.providers(module, kind, root, extras), []
    return catalog.provider(module, provider_type, kind, root, extras), []


def modules_command(
    name: Optional[str] = typer.Argument(None, help="A module name for its details, e.g. payments"),
    as_json: bool = typer.Option(False, "--json", help=output.JSON_OPTION_HELP),
    directory: Optional[str] = typer.Option(None, "--dir", "-d", help=output.DIR_OPTION_HELP),
    extras: Optional[str] = typer.Option(None, "--extras", help=EXTRAS_OPTION_HELP),
) -> None:
    """List Kirak's modules, or show one module in full."""
    def compute() -> output.Result:
        return modules_facts(name, directory, _extras(extras))

    render = _render_modules if name is None else _render_module
    output.run("modules", as_json, compute, render, _redactor(directory))


def providers_command(
    module: str = typer.Argument(..., help="Module, e.g. payments, notifications, vector"),
    provider_type: Optional[str] = typer.Argument(None, metavar="[TYPE]", help="A provider type for its details"),
    kind: Optional[str] = typer.Option(None, "--kind", "-k", help="Provider kind, e.g. email (notifications), store (vector)"),
    as_json: bool = typer.Option(False, "--json", help=output.JSON_OPTION_HELP),
    directory: Optional[str] = typer.Option(None, "--dir", "-d", help=output.DIR_OPTION_HELP),
    extras: Optional[str] = typer.Option(None, "--extras", help=EXTRAS_OPTION_HELP),
) -> None:
    """List a module's providers, or show one provider in full (settings, secrets, example)."""
    def compute() -> output.Result:
        return providers_facts(module, provider_type, kind, directory, _extras(extras))

    render = _render_providers if provider_type is None else _render_provider
    output.run("providers", as_json, compute, render, _redactor(directory))


def catalog_command(
    as_json: bool = typer.Option(False, "--json", help=output.JSON_OPTION_HELP),
    directory: Optional[str] = typer.Option(None, "--dir", "-d", help=output.DIR_OPTION_HELP),
    extras: Optional[str] = typer.Option(None, "--extras", help=EXTRAS_OPTION_HELP),
    env_names_file: Optional[str] = typer.Option(None, "--env-names-file", help=output.ENV_NAMES_FILE_HELP),
) -> None:
    """Everything Kirak knows -- modules, providers, core facts -- as one document."""
    def compute() -> output.Result:
        root, available = _root(directory), _extras(extras)
        if root is None:
            return catalog.installed_catalog(available), []
        names = read_env_names_file(env_names_file) if env_names_file else set_env_names(root)
        return catalog.project_catalog(root, available, env_names=names), []

    output.run("catalog", as_json, compute, _render_catalog, _redactor(directory))

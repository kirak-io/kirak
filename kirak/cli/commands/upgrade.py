# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
kirak upgrade -- move a project's files to the installed Kirak version.

    kirak upgrade check    what upgrading changes: the upgrade steps and their file edits, the
                           problems left after them, Kirak tables not yet in migrations/, and
                           schemas exported from another version. Writes nothing.
    kirak upgrade          the upgrade steps' edits as diffs (dry run).
    kirak upgrade --apply  writes them and sets kirak.json "kirak_version" to the installed Kirak.

Reads the project's files only: no database access, no project code imported.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import typer

from kirak import schemas
from kirak.catalog.project import SCHEMAS_STALE
from kirak.cli import output
from kirak.cli.project import developer_redactor, require_project_root
from kirak.core.builtin_models import load_builtin_models
from kirak.core.utils.ids import stored_id_types, with_id_types
from kirak.core.problems import Problem, has_errors, warning
from kirak.upgrade import (
    AGENTS_DIR,
    LOCAL_FILE,
    MANIFEST_FILE,
    MCP_DIR,
    STATUS_AHEAD,
    STATUS_CURRENT,
    STATUS_UNKNOWN,
    UpgradePlan,
    plan_upgrade,
)

SNAPSHOT_FILE = "migrations/models_snapshot.json"

upgrade_app = typer.Typer(name="upgrade", invoke_without_command=True)


def _redactor(directory: Optional[str]):
    return developer_redactor(Path(directory) if directory else None)


# ---------------------------------------------------------------------------
# kirak upgrade [--apply]
# ---------------------------------------------------------------------------

def upgrade_facts(directory: Optional[str] = None, apply: bool = False) -> output.Result:
    """What `kirak upgrade` reports; with apply, the changed files are written."""
    plan = plan_upgrade(require_project_root(directory))
    data = plan.facts()
    data["written"] = []
    if apply and not has_errors(plan.problems):
        data["written"] = plan.files.write()
    return data, plan.problems


def _render_upgrade(data: Dict[str, Any]) -> Any:
    from rich.console import Group

    lines = [_version_line(data)]
    if not data["changes"]:
        return Group("\n".join(lines), output.ok("Nothing to change."))
    lines.extend(_step_lines(data))
    for change in data["changes"]:
        lines.append("")
        lines.append(change["diff"].rstrip("\n"))
    lines.append("")
    if data["written"]:
        outcome = output.ok(f"Written: {', '.join(data['written'])}.",
                            "Next: `kirak validate`, then `kirak db makemigrations` if Kirak's tables changed.")
    else:
        outcome = output.hint("Dry run: nothing written.", "Run `kirak upgrade --apply` to write these changes.")
    return Group("\n".join(lines), outcome)


@upgrade_app.callback()
def _upgrade_callback(
    ctx: typer.Context,
    apply: bool = typer.Option(False, "--apply", help="Write the changes and set kirak.json \"kirak_version\" to the installed Kirak."),
    as_json: bool = typer.Option(False, "--json", help=output.JSON_OPTION_HELP),
    directory: Optional[str] = typer.Option(None, "--dir", "-d", help=output.DIR_OPTION_HELP),
) -> None:
    """Move the project's files to the installed Kirak version. Shows the changes as diffs; --apply writes them."""
    if ctx.invoked_subcommand is not None:
        return
    output.run("upgrade", as_json, lambda: upgrade_facts(directory, apply), _render_upgrade, lambda: _redactor(directory))


# ---------------------------------------------------------------------------
# kirak upgrade check
# ---------------------------------------------------------------------------

def _validation_overrides(plan: UpgradePlan) -> Dict[str, Any]:
    """The upgraded files as `kirak validate` drafts, so the check reports what is left after the upgrade."""
    overrides: Dict[str, Any] = {}
    for relative in plan.files.changed():
        data = plan.files.documents[relative]
        stem = Path(relative).stem
        if relative == MANIFEST_FILE:
            overrides["manifest"] = data
        elif relative == LOCAL_FILE:
            overrides["manifest_local"] = data
        elif relative.startswith(f"{AGENTS_DIR}/"):
            overrides[f"agent:{stem}"] = data
        elif relative.startswith(f"{MCP_DIR}/"):
            overrides[f"mcp:{stem}"] = data
        elif relative.count("/") == 1 and relative.startswith("models/") and stem != "models":
            overrides[f"model:{stem}"] = data
        else:
            overrides["models"] = data
    return overrides


def _enabled_modules(plan: UpgradePlan) -> List[str]:
    from kirak.core.manifest import _merge_override

    manifest = plan.files.manifest() or {}
    local = plan.files.local_manifest()
    merged = _merge_override(manifest, local) if local is not None else manifest
    modules = merged.get("modules")
    return [m for m in modules if isinstance(m, str)] if isinstance(modules, list) else []


def _builtin_tables(root: Path, plan: UpgradePlan) -> Optional[Dict[str, List[str]]]:
    """Kirak's own tables that migrations/ does not have yet, or has in another shape; None
    without a snapshot (the project has no migrations yet)."""
    snapshot_path = root / SNAPSHOT_FILE
    if not snapshot_path.is_file():
        return None
    snapshot = stored_id_types(json.loads(snapshot_path.read_text(encoding="utf-8-sig")))
    from kirak.cli.migration_diff import _load_project_models

    # The app's models decide whether the membership table exists and its tenant_id type; an
    # upgrade does not change the tenant keys, so the project's current models are enough.
    builtin = with_id_types(load_builtin_models(_enabled_modules(plan), _load_project_models(root)))
    return {
        "added": sorted(name for name in builtin if name not in snapshot),
        "changed": sorted(name for name in builtin if name in snapshot and snapshot[name] != builtin[name]),
    }


def check_facts(directory: Optional[str] = None) -> output.Result:
    """What `kirak upgrade check` reports; shared with the dev MCP server."""
    from kirak.__version__ import __version__
    from kirak.validation import validate_project

    root = require_project_root(directory)
    plan = plan_upgrade(root)
    data = plan.facts()
    problems: List[Problem] = list(plan.problems)
    data["builtin_tables"] = None
    data["schemas_stale"] = []
    if plan.status == STATUS_AHEAD or has_errors(plan.problems):
        return data, problems

    problems.extend(validate_project(root, overrides=_validation_overrides(plan)))
    data["builtin_tables"] = _builtin_tables(root, plan)
    for path in schemas.stale_exports(root, __version__):
        relative = path.relative_to(root).as_posix()
        data["schemas_stale"].append(relative)
        problems.append(warning(SCHEMAS_STALE, "A schema in .kirak/ was exported from another Kirak version; run `kirak schema` to update it.", relative))
    return data, problems


def _version_line(data: Dict[str, Any]) -> str:
    project = data["project_kirak_version"] or "not set"
    status = {STATUS_CURRENT: "up to date", STATUS_UNKNOWN: "unknown"}.get(data["status"], data["status"])
    return f"kirak.json kirak_version: {project}   Installed Kirak: {data['installed_kirak_version']}   ({status})"


def _step_lines(data: Dict[str, Any]) -> List[str]:
    if not data["steps"]:
        return ["Upgrade steps: none"]
    return ["Upgrade steps:", *(f"  {s['version']}  {s['id']}: {s['summary']}" for s in data["steps"])]


def _render_check(data: Dict[str, Any]) -> str:
    lines = [_version_line(data), *_step_lines(data)]
    changed = [change["file"] for change in data["changes"]]
    lines.append(f"Files kirak upgrade --apply changes: {', '.join(changed) or 'none'}")
    tables = data["builtin_tables"]
    if tables is None:
        lines.append("Kirak tables: no migrations snapshot")
    elif tables["added"] or tables["changed"]:
        lines.append(f"Kirak tables not in migrations/: added {', '.join(tables['added']) or 'none'}; "
                     f"changed {', '.join(tables['changed']) or 'none'} (run kirak db makemigrations)")
    else:
        lines.append("Kirak tables: migrations/ is up to date")
    lines.append(f"Exported schemas: {'stale (run kirak schema)' if data['schemas_stale'] else 'up to date or not exported'}")
    return "\n".join(lines)


@upgrade_app.command("check")
def check_command(
    as_json: bool = typer.Option(False, "--json", help=output.JSON_OPTION_HELP),
    directory: Optional[str] = typer.Option(None, "--dir", "-d", help=output.DIR_OPTION_HELP),
) -> None:
    """Report what upgrading to the installed Kirak changes, and what is left for a person. Writes nothing."""
    output.run("upgrade check", as_json, lambda: check_facts(directory), _render_check, lambda: _redactor(directory))

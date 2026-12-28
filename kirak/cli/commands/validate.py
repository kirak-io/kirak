# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
kirak validate -- check a project's models, kirak.json, agent files and MCP server files.

Every problem is reported at once, each with a stable code (docs/reference/problem-codes.md).
Drafts can be checked before they are written: --file (or - for stdin) replaces the file
of the kind being validated, --override KIND=PATH replaces any file; both are checked
together with the rest of the project and nothing is written. --code also reads the
project's Python files (hooks, imports, custom routes) without running them.

Model changes no migration covers are a warning: `kirak deploy` refuses them.
"""

from __future__ import annotations

import dataclasses
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import typer

from kirak.cli import output
from kirak.cli.commands.catalog import EXTRAS_OPTION_HELP
from kirak.cli.migration_diff import unmigrated_warnings
from kirak.cli.project import (
    set_env_names,
    developer_redactor,
    read_env_names_file,
    require_project_root,
)
from kirak.core.problems import ERROR, Problem, UsageError, has_errors
from kirak.validation import AGENTS_DIR, KINDS, MCP_DIR, validate_code, validate_project

BAD_ARGUMENT = "bad_argument"
STDIN = "-"
# Errors in these files say nothing of the models or kirak.json
_OTHER_FILES = (f"{AGENTS_DIR}/", f"{MCP_DIR}/", "integrations/")


def _load_json(source: str, reject_duplicate_keys: bool = False) -> Any:
    from kirak.core.tool_declarations import loads_config

    text = sys.stdin.read() if source == STDIN else Path(source).read_text(encoding="utf-8-sig")
    try:
        # An MCP server file loses a tool to a duplicate key, so its drafts are read like startup reads it.
        return loads_config(text) if reject_duplicate_keys else json.loads(text)
    except ValueError as exc:
        raise UsageError(BAD_ARGUMENT, f"{source} is not valid JSON: {exc}") from exc


def _models_draft(file: str) -> Dict[str, Any]:
    """A whole models.json, or one model (as in a models/ directory) named after its file."""
    draft = _load_json(file)
    if not (isinstance(draft, dict) and ("table" in draft or "schema" in draft)):
        return {"models": draft}
    if file == STDIN:
        raise UsageError(BAD_ARGUMENT, "For one model from stdin use --override model:<name>=-")
    return {f"model:{Path(file).stem}": draft}


def _kinds(kind: Optional[str]) -> Optional[List[str]]:
    """The kinds a `kirak validate` argument names: one, or several separated by commas."""
    if kind is None:
        return None
    kinds = [k.strip() for k in kind.split(",") if k.strip()]
    if not kinds or any(k not in KINDS for k in kinds):
        raise UsageError(BAD_ARGUMENT, f"Unknown kind '{kind}'. Choose one or more of: {', '.join(KINDS)}")
    return kinds


def _overrides(kind: Optional[str], file: Optional[str], override: List[str]) -> Dict[str, Any]:
    drafts: Dict[str, Any] = {}
    if file is not None:
        if kind is None or "," in kind:
            raise UsageError(BAD_ARGUMENT, "--file needs one kind: kirak validate models|manifest|agents|mcp --file PATH")
        if kind == "agents":
            if file == STDIN:
                raise UsageError(BAD_ARGUMENT, "For an agent from stdin use --override agent:<name>=-")
            drafts[f"agent:{Path(file).stem}"] = _load_json(file)
        elif kind == "mcp":
            if file == STDIN:
                raise UsageError(BAD_ARGUMENT, "For an MCP server file from stdin use --override mcp:<name>=-")
            drafts[f"mcp:{Path(file).stem}"] = _load_json(file, reject_duplicate_keys=True)
        elif kind == "models":
            drafts.update(_models_draft(file))
        else:
            drafts[kind] = _load_json(file)
    for item in override:
        key, sep, source = item.partition("=")
        if not sep or not key or not source:
            raise UsageError(BAD_ARGUMENT, f"--override takes KIND=PATH (got '{item}')")
        drafts[key.strip()] = _load_json(source.strip(), reject_duplicate_keys=key.strip().startswith("mcp:"))
    return drafts


def _count(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def _render(data: Dict[str, Any]) -> output.Gutter:
    warnings = _count(data["warnings"], "warning")
    if not data["valid"]:
        rows = [(output.ERROR_LABEL, f"{_count(data['errors'], 'error')}, {warnings}.", "")]
    elif data["warnings"]:
        rows = [(output.OK_LABEL, f"Valid, with {warnings}.", "")]
    else:
        rows = [(output.OK_LABEL, "No problems found.", "")]
    skipped = data.get("not_checked") or []
    if skipped:
        rows.append((output.HINT_LABEL, f"Not checked ({len(skipped)}, computed names or paths):", ""))
        rows.extend(("", f"{item['file']}:{item['line']}: {item['reason']}", "") for item in skipped)
    return output.Gutter(rows)


def _by_file(problems: List[Problem]) -> Dict[str, List[Problem]]:
    """Each file's problems, files in the order they first appear; problems of no file first."""
    groups: Dict[str, List[Problem]] = {"": []}
    for problem in problems:
        groups.setdefault(problem.file, []).append(problem)
    return groups


def problems_by_file(problems: List[Problem]) -> Any:
    """The problems under one heading per file (warnings merged within a file)."""
    from rich.console import Group
    from rich.text import Text

    parts: List[Any] = []
    for file, group in _by_file(problems).items():
        if not group:
            continue
        if parts:
            parts.append("")
        if file:
            parts.append(Text(file, style="bold"))
        # The heading names the file, so each problem shows only its path in it.
        parts.append(output.problems_view([dataclasses.replace(p, file="") for p in group]))
    return Group(*parts)


def _migrations_checkable(kinds: Optional[List[str]], drafts: Optional[Dict[str, Any]], problems: List[Problem]) -> bool:
    """Whether the models can be compared with the migrations: the project's own files, without errors."""
    if drafts or (kinds is not None and "models" not in kinds):
        return False
    return not any(p.severity == ERROR and not p.file.startswith(_OTHER_FILES) for p in problems)


def validate_facts(
    kind: Optional[str] = None,
    drafts: Optional[Dict[str, Any]] = None,
    strict: bool = False,
    extras: Optional[List[str]] = None,
    env_names_file: Optional[str] = None,
    directory: Optional[str] = None,
    code: bool = False,
    migrations: bool = True,
) -> output.Result:
    """What `kirak validate` reports, with drafts already parsed ({override key: JSON});
    shared with the dev MCP server. code: also read the project's Python files (--code).
    migrations: warn of model changes no migration covers."""
    kinds = _kinds(kind)
    root = require_project_root(directory)
    names = read_env_names_file(env_names_file) if env_names_file else set_env_names(root)
    problems = validate_project(
        root, dict(drafts or {}), strict=strict, env_names=names, available_extras=extras, only=kinds,
    )
    unmigrated: List[Problem] = []
    if migrations and _migrations_checkable(kinds, drafts, problems):
        unmigrated = unmigrated_warnings(root, find_cause="")  # its default names this command
    checked = kinds or list(KINDS)
    not_checked: List[Dict[str, Any]] = []
    if code:
        code_problems, not_checked = validate_code(root, dict(drafts or {}))
        problems = problems + code_problems
        checked.append("code")
    problems = problems + unmigrated
    errors = sum(1 for p in problems if p.severity == "error")
    data = {
        "valid": not has_errors(problems),
        "checked": checked,
        "errors": errors,
        "warnings": len(problems) - errors,
    }
    if code:
        data["not_checked"] = not_checked
    return data, problems


def validate_command(
    kind: Optional[str] = typer.Argument(None, help="Only check these kinds, comma-separated: models, manifest, agents, mcp, integrations"),
    file: Optional[str] = typer.Option(None, "--file", "-f", help="A draft to check instead of the project's file of this kind (- for stdin)"),
    override: List[str] = typer.Option([], "--override", help="KIND=PATH: models, model:<name>, manifest, manifest_local, agent:<name>, mcp:<name> (repeatable; PATH may be -)"),
    strict: bool = typer.Option(False, "--strict", help="Treat models without an access block as errors (like strict_access)"),
    code: bool = typer.Option(False, "--code", help="Also check hooks, imports and custom routes in the project's Python files (read, never run)"),
    extras: Optional[str] = typer.Option(None, "--extras", help=EXTRAS_OPTION_HELP),
    env_names_file: Optional[str] = typer.Option(None, "--env-names-file", help=output.ENV_NAMES_FILE_HELP),
    as_json: bool = typer.Option(False, "--json", help=output.JSON_OPTION_HELP),
    directory: Optional[str] = typer.Option(None, "--dir", "-d", help=output.DIR_OPTION_HELP),
) -> None:
    """Check the project's models, kirak.json, agent files and MCP server files (all problems at once)."""
    def compute() -> output.Result:
        available = [e.strip() for e in extras.split(",") if e.strip()] if extras is not None else None
        return validate_facts(kind, _overrides(kind, file, override), strict, available, env_names_file,
                              directory, code)

    output.run("validate", as_json, compute, _render, lambda: developer_redactor(Path(directory) if directory else None),
               problems_render=problems_by_file)

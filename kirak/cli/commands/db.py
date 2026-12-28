# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
kirak db -- database migration commands.

  kirak db makemigrations [NAME]     Diff models vs. snapshot -> new migration file
      [--allow-data-loss]            ... with the drops of removed tables and columns
      [--review]                     ... or what strict mode refuses, as commented SQL to finish
      [--dry-run [--json]]           ... or only show the SQL
      [--check [--json]]             ... or exit 1 when a model change has no migration yet
  kirak db makemigrations NAME --empty   An empty migration for hand-written SQL
  kirak db makemigrations --merge    Merge a models_snapshot.json in a git conflict
      [BASE OURS THEIRS] [--json]    ... or three files, into OURS (a git merge driver)
  kirak db diff --against DIR        Compare the models with another project's [--json]
  kirak db migrate                   Apply all pending migrations
  kirak db status [--json]           Show applied/pending migrations
      [--deployed]                   ... or the deployed database's, from Studio
  kirak db reset --force             Drop all tables (dev only)

Every command runs in the project root: the nearest directory, from the current one
upwards, that contains kirak.json. So they work from any subdirectory of a project.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import typer

from kirak.cli import output
from kirak.cli.ddl import DIALECTS, dialect_of
from kirak.cli.deploy import placement
from kirak.cli.diff import compute_diff, destructive_changes
from kirak.cli.migration_diff import (_NO_SNAPSHOT_MESSAGE, _SNAPSHOT_FILE, NO_SNAPSHOT, REVIEW_LINE, UNSAFE_CHANGE,
                                      _check_facts, _diff, _load_project_models, _project_root, _snapshot_path,
                                      unmigrated_warnings)
from kirak.cli.snapshot_merge import merge_snapshots, snapshot_text
from kirak.cli.project import BAD_ARGUMENT, NOT_A_PROJECT, developer_redactor, find_project_root, require_project_root
from kirak.core.manifest import DEFAULT_MANIFEST_FILENAME
from kirak.core.problems import CommandError, UsageError
from kirak.cli.runner import deployed_status, drop_all_tables, get_status, migration_version, run_migrate
from kirak.core.database.factory import get_database_config
from kirak.core.problems import Problem, error
from kirak.catalog.project import INVALID_JSON, migration_file_missing, summarize_migration_status

app = typer.Typer(help="Database migration commands.")


@app.callback()
def _enter_project_root(ctx: typer.Context) -> None:
    # Where the command was typed: --merge's file arguments are relative to it.
    ctx.obj = Path.cwd()
    # kirak.json, .env and migrations/ are all resolved from the current directory
    # (here and in get_database_config), so run from the project root.
    root = find_project_root()
    if root is not None:
        os.chdir(root)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _ensure_migrations_dir() -> Path:
    d = _project_root() / "migrations"
    d.mkdir(exist_ok=True)
    return d


def _echo_error(text: str, *details: str) -> None:
    output.echo(output.error(text, *details), developer_redactor(), err=True)


def _echo_problem(problem: Problem) -> None:
    output.echo_problems([problem], developer_redactor())


# A refusal is one text: the cause, then the sentences that say how to fix it.
_SENTENCE_BREAK_RE = re.compile(r"(?<=\.)\s+(?=[A-Z])")


def _echo_refusal(code: str, text: str) -> None:
    cause, *fix = _SENTENCE_BREAK_RE.split(text)
    _echo_problem(error(code, cause, hint="\n".join(fix)))


def _now_iso() -> str:
    return datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_VERSION_FORMAT = "%Y%m%d%H%M%S"
_VERSION_RE = re.compile(r"^\d{14}$")


def _migration_version(migrations_dir: Path) -> str:
    """The UTC time to the second, moved past the newest existing migration so two files
    never share a version (migrate keys applied files by it) and a new file sorts last."""
    version = datetime.now(tz=timezone.utc).replace(tzinfo=None, microsecond=0)
    existing = [migration_version(path) for path in migrations_dir.glob("[0-9]*.sql")]
    latest = max((v for v in existing if _VERSION_RE.match(v)), default=None)
    if latest is not None:
        version = max(version, datetime.strptime(latest, _VERSION_FORMAT) + timedelta(seconds=1))
    return version.strftime(_VERSION_FORMAT)


_DIALECT_LABELS = {"mysql": "MySQL", "postgresql": "PostgreSQL", "sqlite": "SQLite"}


def _build_migration_file(version: str, name: str, blocks: Dict[str, str], notes: list) -> str:
    """The migration file: a header, then one block of SQL per dialect."""
    header_lines = [
        f"-- Kirak Migration: {version}_{name}",
        f"-- Generated: {_now_iso()}",
    ]
    for note in notes:
        header_lines.append(f"-- {note}")
    header = "\n".join(header_lines) + "\n\n"
    body = "\n".join(
        f"-- BEGIN:{dialect.upper()}\n{blocks[dialect]}\n-- END:{dialect.upper()}\n" for dialect in DIALECTS
    )
    return header + body


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

# How MySQL (1049) and PostgreSQL report a database that was never created.
_NO_DATABASE_RE = re.compile(r"unknown database|database \S+ does not exist", re.IGNORECASE)
# How the drivers report a server nobody answers on (asyncpg's OSError on Linux / Windows, MySQL 2003).
_UNREACHABLE_RE = re.compile(r"connection refused|connect call failed|refused the network connection|"
                             r"can't connect to mysql server", re.IGNORECASE)
# How PostgreSQL and MySQL (1045) report a wrong user or password.
_LOGIN_FAILED_RE = re.compile(r"password authentication failed|access denied for user .*\(using password",
                              re.IGNORECASE)
_SQLITE_OPEN_FAILED_RE = re.compile(r"unable to open database file", re.IGNORECASE)

DB_UNREACHABLE = "db_unreachable"
DB_AUTH_FAILED = "db_auth_failed"


def _db_error_code(text: str) -> str:
    if _UNREACHABLE_RE.search(text):
        return DB_UNREACHABLE
    if _LOGIN_FAILED_RE.search(text):
        return DB_AUTH_FAILED
    return output.COMMAND_FAILED


def _echo_db_error(exc: Exception, *then: str) -> None:
    """The database error as an error block: the driver's text, then what to do. Its code is the one
    `--json` reports for it."""
    advice = [line for line in (_db_error_hint(str(exc)), *then) if line]
    _echo_problem(error(_db_error_code(str(exc)), str(exc), hint="\n".join(advice)))


def _db_error_hint(text: str) -> str:
    if _NO_DATABASE_RE.search(text):
        name = get_database_config()["database"]
        return (f"The database does not exist yet: create it on the server (CREATE DATABASE {name};), "
                "then run the command again.")
    if _SQLITE_OPEN_FAILED_RE.search(text):
        path = get_database_config()["database"]
        return (f"Could not open the SQLite database file {path}: check that its folder exists and "
                "can be written to (database.name in kirak.json).")
    # The driver's text does not say which server it tried, so name it from kirak.json.
    if _UNREACHABLE_RE.search(text):
        cfg = get_database_config()
        return (f"Could not reach the database server at {cfg['host']}:{cfg['port']}: check that it is "
                "running and that database.host and database.port in kirak.json are right.")
    if _LOGIN_FAILED_RE.search(text):
        cfg = get_database_config()
        return (f"The database server at {cfg['host']}:{cfg['port']} refused the login of user "
                f"'{cfg['user']}': check database.user in kirak.json and DB_PASSWORD in .env.")
    return ""


DROPS_NEED_CONFIRMATION = "drops_need_confirmation"


def _write_snapshot(path: Path, models: Dict[str, Any]) -> None:
    # LF on Windows too: git stores a merge driver's result as it is, without converting line ends.
    path.write_text(snapshot_text(models), encoding="utf-8", newline="\n")


def _preview_facts(review: bool = False) -> output.Result:
    require_project_root()
    diff = _diff(review)
    if diff is None:
        return None, [error(NO_SNAPSHOT, _NO_SNAPSHOT_MESSAGE, "migrations/models_snapshot.json")]
    if diff["problems"]:
        return None, [error(UNSAFE_CHANGE, problem, "migrations/models_snapshot.json") for problem in diff["problems"]]
    return {key: diff[key] for key in ("changes", *DIALECTS, "notes", "drops")}, []


def _render_check(data: Dict[str, Any]) -> str:
    if data["migrated"]:
        return "Every model change has a migration."
    lines = ["Not migrated yet:", *(f"  {note}" for note in data["notes"])]
    if data["refused"]:
        lines.extend(["Refused (makemigrations cannot write these as they are):",
                      *(f"  {problem}" for problem in data["refused"])])
    return "\n".join(lines)


def _write_empty_migration(name: str) -> None:
    """A migration with an empty block per dialect, for SQL the models do not describe. The
    snapshot is left as it is: the file changes no model."""
    migrations_dir = _ensure_migrations_dir()
    version = _migration_version(migrations_dir)
    notes = ["Write each database's SQL between its BEGIN and END lines.",
             "For each table or column it drops, add a header line '-- + DROP: table' or "
             "'-- + DROP: table.column', so a deploy asks before deleting the data."]
    path = migrations_dir / f"{version}_{name}.sql"
    path.write_text(_build_migration_file(version, name, {dialect: "" for dialect in DIALECTS}, notes),
                    encoding="utf-8")
    typer.echo(f"Created: {path}")


def _render_preview(data: Dict[str, Any]) -> str:
    if not data["changes"]:
        return "No changes detected -- models match the snapshot."
    lines: List[str] = []
    for dialect in DIALECTS:
        if lines:
            lines.append("")
        lines.extend([f"-- {_DIALECT_LABELS[dialect]}", *data[dialect]])
    lines.extend(f"-- {note}" for note in data["notes"])
    return "\n".join(lines)


def _diff_against_facts(against: str) -> output.Result:
    # The folder itself, not a project above it: a wrong path inside a project must not be
    # compared against that project.
    before = Path(against)
    if not (before / DEFAULT_MANIFEST_FILENAME).is_file():
        raise UsageError(NOT_A_PROJECT, f"{before.resolve()} has no {DEFAULT_MANIFEST_FILENAME}: "
                                        "--against takes the root folder of the project to compare with.")
    old_models = _load_project_models(before)
    new_models = _load_project_models()
    statements, notes = compute_diff(old_models, new_models, "mysql")
    return {
        "changes": bool(statements),
        "destructive": destructive_changes(old_models, new_models),
        "notes": notes,
    }, []


def _describe(change: Dict[str, str]) -> str:
    if change["type"] == "drop_table":
        return f"DROP TABLE {change['table']} (model {change['model']})"
    return f"DROP COLUMN {change['table']}.{change['field']}"


def _render_diff(data: Dict[str, Any]) -> str:
    if not data["changes"] and not data["destructive"]:
        return "No changes detected."
    lines = [f"-- {note}" for note in data["notes"]]
    if data["destructive"]:
        lines.append("Destructive changes (they drop data):")
        lines.extend(f"  {_describe(change)}" for change in data["destructive"])
    return "\n".join(lines)


@app.command("diff")
def db_diff(
    against: str = typer.Option(..., "--against", help="The project folder to compare with: the 'before' side (relative to the project root)"),
    as_json: bool = typer.Option(False, "--json", help=output.JSON_OPTION_HELP),
) -> None:
    """Compare this project's models with another project's and list the changes that drop data."""
    output.run("db diff", as_json, lambda: _diff_against_facts(against), _render_diff, lambda: developer_redactor())


SNAPSHOT_CONFLICT = "snapshot_conflict"
_GIT_TIMEOUT_SECONDS = 10
# git's numbers for the versions of a file in conflict (git ls-files -u, git show :N:path).
_BASE_STAGE, _OURS_STAGE, _THEIRS_STAGE = "1", "2", "3"
_MERGE_FILES_HINT = "Or pass the three versions as files: kirak db makemigrations --merge BASE OURS THEIRS."
_SNAPSHOT_CONFLICT_HINT = ("Stop the merge (git merge --abort). On one branch, change the model to the definition to"
                           " keep, run `kirak db makemigrations`, commit, and merge again: a change that is the same on"
                           " both sides merges.")


def _git(*args: str) -> bytes:
    try:
        result = subprocess.run(["git", *args], capture_output=True, timeout=_GIT_TIMEOUT_SECONDS)
    except FileNotFoundError as exc:
        raise CommandError(output.COMMAND_FAILED, "git is not installed or not on PATH.",
                           hint=_MERGE_FILES_HINT) from exc
    if result.returncode != 0:
        raise CommandError(output.COMMAND_FAILED, f"git {args[0]}: {result.stderr.decode('utf-8', 'replace').strip()}",
                           hint=_MERGE_FILES_HINT)
    return result.stdout


def _conflict_versions() -> List[bytes]:
    """The snapshot's base, ours and theirs, which git keeps while the file is in conflict. No base
    (both branches made their first migration) is empty."""
    entries = _git("ls-files", "--unmerged", "-z", "--", _SNAPSHOT_FILE).decode("utf-8").split("\0")
    # An entry is "<mode> <object> <stage>\t<path>".
    stages = {entry.split("\t")[0].split()[2] for entry in entries if entry}
    if not stages:
        raise CommandError(output.COMMAND_FAILED, f"{_SNAPSHOT_FILE} is not in a git conflict: nothing to merge.",
                           hint=_MERGE_FILES_HINT)
    if not {_OURS_STAGE, _THEIRS_STAGE} <= stages:
        raise CommandError(output.COMMAND_FAILED, f"One side of the merge deleted {_SNAPSHOT_FILE}.",
                           hint="Keep the file (git add) if its migrations stay, or delete it (git rm).")
    # ./ makes the path relative to the project, which can be a subfolder of the repository.
    return [_git("show", f":{stage}:./{_SNAPSHOT_FILE}") if stage in stages else b""
            for stage in (_BASE_STAGE, _OURS_STAGE, _THEIRS_STAGE)]


def _read_version(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise UsageError(BAD_ARGUMENT, f"Cannot read {path}: {exc.strerror}") from exc


def _parse_version(label: str, content: bytes) -> Dict[str, Any]:
    try:
        models = json.loads(content)
    except ValueError as exc:
        raise CommandError(INVALID_JSON, f"The {label} version of the snapshot is not valid JSON: {exc}") from exc
    if not isinstance(models, dict) or not all(isinstance(model, dict) for model in models.values()):
        raise CommandError(INVALID_JSON, f"The {label} version is not a models_snapshot.json: an object of model name"
                                         " -> model.")
    return models


def _merge_facts(paths: List[Path]) -> output.Result:
    """Merge the snapshot's three versions, from git or from `paths` (base, ours, theirs), and write
    the result over the project's snapshot, or over ours as git expects of a merge driver. On a
    conflict nothing is written. The models are not read."""
    if paths:
        target = paths[1]
        base, ours, theirs = (_read_version(path) for path in paths)
    else:
        target = require_project_root() / _SNAPSHOT_FILE
        base, ours, theirs = _conflict_versions()
    # git gives a merge driver an empty base when the file is new on both branches.
    base_models = _parse_version("base", base) if base.strip() else {}
    merged, conflicts = merge_snapshots(base_models, _parse_version("ours", ours), _parse_version("theirs", theirs))
    if conflicts:
        return None, [error(SNAPSHOT_CONFLICT,
                            f"{conflict.where} changed on both sides: ours {conflict.ours}, theirs {conflict.theirs}.",
                            _SNAPSHOT_FILE, conflict.where, hint=_SNAPSHOT_CONFLICT_HINT)
                      for conflict in conflicts]
    _write_snapshot(target, merged)
    return {"written": str(target) if paths else _SNAPSHOT_FILE, "from_git": not paths}, []


def _render_merge(data: Dict[str, Any]) -> str:
    merged = f"Merged: {data['written']}"
    if not data["from_git"]:
        return merged
    return (f"{merged}\nNext: git add {data['written']}, finish the merge, then run"
            " `kirak db makemigrations --check`.")


_AUTO_NAME = "auto"


def _refuse_bad_flags(names: List[str], as_json: bool, dry_run: bool, allow_data_loss: bool, review: bool, check: bool,
                      empty: bool, merge: bool) -> None:
    usage = ""
    if merge and (dry_run or allow_data_loss or review or check or empty):
        usage = "--merge cannot be combined with --dry-run, --check, --empty, --review or --allow-data-loss."
    elif merge and len(names) not in (0, 3):
        usage = "--merge takes no files (it reads the git conflict) or three: --merge BASE OURS THEIRS."
    elif not merge and len(names) > 1:
        usage = "makemigrations takes one name."
    elif sum((dry_run, check, empty)) > 1:
        usage = "--dry-run, --check and --empty cannot be combined."
    elif as_json and not (dry_run or check or merge):
        usage = "--json needs --dry-run, --check or --merge."
    elif review and allow_data_loss:
        usage = "--allow-data-loss has no effect with --review: --review writes the drops commented."
    elif (check or empty) and (review or allow_data_loss):
        usage = f"--review and --allow-data-loss do not apply to {'--check' if check else '--empty'}."
    elif empty and names in ([], [_AUTO_NAME]):
        usage = "--empty needs a name for the migration: kirak db makemigrations <name> --empty."
    if usage:
        _echo_error(usage)
        raise typer.Exit(output.EXIT_USAGE)


@app.command("makemigrations")
def db_makemigrations(
    ctx: typer.Context,
    names: Optional[List[str]] = typer.Argument(
        None, metavar="[NAME]", help="Name suffix for the migration file. With --merge: no name, or the files "
                                     "BASE OURS THEIRS."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show the SQL without writing the migration or the snapshot"),
    as_json: bool = typer.Option(False, "--json", help=output.JSON_OPTION_HELP + " Needs --dry-run, --check or --merge."),
    allow_data_loss: bool = typer.Option(
        False, "--allow-data-loss",
        help="Write the drops of removed tables and columns: their data is deleted when the migration runs."),
    review: bool = typer.Option(
        False, "--review",
        help="Write the changes strict mode refuses, and the drops, as commented SQL to finish by hand. "
             "The file is marked for review."),
    check: bool = typer.Option(
        False, "--check",
        help="Exit 1 when a model change has no migration yet, naming what makemigrations would write, drop "
             "and refuse. Writes nothing."),
    empty: bool = typer.Option(
        False, "--empty", help="Write an empty migration for hand-written SQL. The snapshot is not changed."),
    merge: bool = typer.Option(
        False, "--merge",
        help="Merge a models_snapshot.json in a git conflict as data, instead of generating a migration. With "
             "BASE OURS THEIRS: merge those files into OURS, as a git merge driver does."),
) -> None:
    """Diff current models against the snapshot and generate a migration file."""
    names = names or []
    _refuse_bad_flags(names, as_json, dry_run, allow_data_loss, review, check, empty, merge)
    if merge:
        output.run("db makemigrations", as_json, lambda: _merge_facts([ctx.obj / path for path in names]),
                   _render_merge, lambda: developer_redactor())
    name = names[0] if names else _AUTO_NAME
    if empty:
        _write_empty_migration(name.replace("-", "_"))
        return
    if check:
        output.run("db makemigrations", as_json, _check_facts, _render_check, lambda: developer_redactor())
    if dry_run:
        output.run("db makemigrations", as_json, lambda: _preview_facts(review), _render_preview,
                   lambda: developer_redactor())

    try:
        diff = _diff(review)
    except CommandError as exc:
        _echo_problem(error(exc.code, str(exc), hint=exc.hint, next=exc.next))
        raise typer.Exit(1)
    if diff is None:
        _echo_refusal(NO_SNAPSHOT, _NO_SNAPSHOT_MESSAGE)
        raise typer.Exit(1)
    if diff["problems"]:
        for problem in diff["problems"]:
            _echo_refusal(UNSAFE_CHANGE, problem)
        raise typer.Exit(1)
    if diff["drops"] and not review and not allow_data_loss:
        _echo_problem(error(
            DROPS_NEED_CONFIRMATION,
            f"This migration would delete {', '.join(diff['drops'])}, and the data in them.",
            hint="Run again with --allow-data-loss to write the drops, or keep them in the models. To rename a "
                 "field and keep its data, set renamed_from on it."))
        raise typer.Exit(1)
    migrations_dir = _ensure_migrations_dir()
    snapshot_path = _snapshot_path()
    notes, new_models = diff["notes"], diff["models"]

    if not diff["changes"]:
        output.echo(output.ok("No changes detected -- models match the snapshot."), developer_redactor())
        return

    if diff["initial"] and name == _AUTO_NAME:
        name = "initial"
    name = name.replace("-", "_")
    version = _migration_version(migrations_dir)
    content = _build_migration_file(
        version, name, {dialect: "\n\n".join(diff[dialect]) for dialect in DIALECTS}, notes
    )
    migration_path = migrations_dir / f"{version}_{name}.sql"
    migration_path.write_text(content, encoding="utf-8")
    _write_snapshot(snapshot_path, new_models)
    output.echo(output.ok(f"Created {migration_path}", *notes, "Snapshot updated."), developer_redactor())
    if REVIEW_LINE in notes:
        output.echo(output.warn(f"{migration_path.name} has commented SQL to finish before it can be deployed.",
                                f"Edit the SQL, then delete its '-- {REVIEW_LINE}' line."),
                    developer_redactor(), err=True)


@app.command("migrate")
def db_migrate() -> None:
    """Apply all pending migration files."""
    migrations_dir = _ensure_migrations_dir()
    try:
        applied, skipped, missing = asyncio.run(run_migrate(migrations_dir))
    except CommandError as exc:
        _echo_problem(error(exc.code, str(exc), hint=exc.hint))
        raise typer.Exit(1)
    except Exception as exc:
        _echo_db_error(exc)
        raise typer.Exit(1)
    typer.echo(f"{applied} applied, {skipped} already applied.")
    for name in missing:
        _echo_problem(migration_file_missing(name))


def _status_facts() -> output.Result:
    root = require_project_root()
    try:
        rows = asyncio.run(get_status(root / "migrations"))
    except Exception as exc:
        code = _db_error_code(str(exc))
        if code == output.COMMAND_FAILED:
            raise
        raise CommandError(code, str(exc), hint=_db_error_hint(str(exc))) from exc
    data, problems = summarize_migration_status(rows)
    return data, problems + unmigrated_warnings(root)


def _render_status(data: Dict[str, Any]) -> Any:
    return _status_table(data["migrations"])


_STATUS_STYLES = {"applied": "green", "pending": "yellow"}
_MODIFIED_STYLE = "red"


def _status_table(rows, applied_at: bool = True) -> Any:
    """The migrations as a Rich table (text output only: Rich is imported here). applied_at False: a deployed
    database's rows, which carry no time."""
    if not rows:
        return "No migration files found in migrations/."
    from rich.table import Table
    from rich.text import Text

    table = Table(box=None, pad_edge=False, header_style="bold")
    for column in ("VERSION", "NAME", "STATUS", *(("APPLIED AT",) if applied_at else ())):
        # fold, not Rich's default ellipsis: a name stays whole (and ASCII) on a narrow terminal.
        table.add_column(column, overflow="fold")
    for r in rows:
        shown = f"{r['status']} (OUT OF ORDER)" if r.get("out_of_order") else r["status"]
        status = Text(shown, style=_STATUS_STYLES.get(r["status"], _MODIFIED_STYLE))
        table.add_row(r["version"], r["name"], status, *((r["applied_at"],) if applied_at else ()))
    return table


def _deployed_status_facts(instance: Optional[str] = None) -> output.Result:
    """The migration files the deployed database has applied (from Studio) against migrations/."""
    # Imported here: the Studio client loads httpx, which loads Rich, and no other db command needs it.
    from kirak.cli.deploy import db_status

    root = require_project_root()
    remote = db_status.fetch_deployed_db_status(root, instance)
    data = {
        "target": placement.type_of(remote.get("target", "")),
        "live_version": remote.get("live_version"),
        "migrated_version": remote.get("migrated_version"),
        "migrations": deployed_status(root / "migrations", remote["applied"]),
    }
    return data, []


def _render_deployed_status(data: Dict[str, Any]) -> Any:
    """Where the deployed instance is, then its migrations as `kirak db status` shows the local database's."""
    from rich.console import Group

    live, migrated = data.get("live_version"), data.get("migrated_version")
    files_from = f", migration files of v{migrated}" if migrated and migrated != live else ""
    return Group(f"Deployed: {'v' + str(live) if live else 'no live version'}{files_from} ({data['target']})",
                 _status_table(data["migrations"], applied_at=False))


@app.command("status")
def db_status(
    deployed: bool = typer.Option(False, "--deployed",
                                  help="Show the deployed database's migrations (from Studio), not the local one's."),
    instance: Optional[str] = typer.Option(
        None, "--instance",
        help="With --deployed: which of the project's instances, by name or id. Needed when it has more than one.",
    ),
    as_json: bool = typer.Option(False, "--json", help=output.JSON_OPTION_HELP),
) -> None:
    """Show the status of all migrations (applied / pending / modified), or with --deployed the deployed database's."""
    if instance is not None and not deployed:
        raise typer.BadParameter("--instance goes with --deployed.")
    if deployed:
        output.run("db status", as_json, lambda: _deployed_status_facts(instance), _render_deployed_status,
                   lambda: developer_redactor())
    if as_json:
        output.run(
            "db status", True, _status_facts, _render_status,
            lambda: developer_redactor(),
        )
    migrations_dir = _ensure_migrations_dir()
    try:
        rows = asyncio.run(get_status(migrations_dir))
    except Exception as exc:
        _echo_db_error(exc)
        raise typer.Exit(1)

    output.echo(_status_table(rows), developer_redactor())
    unmigrated = unmigrated_warnings(require_project_root())
    if unmigrated:
        output.echo(output.problems_view(unmigrated), developer_redactor(), err=True)


@app.command("reset")
def db_reset(
    force: bool = typer.Option(False, "--force", help="Required to confirm destructive reset"),
) -> None:
    """Drop ALL tables in the database. Requires --force. Dev use only."""
    if not force:
        _echo_error("This would drop ALL tables, and cannot be undone.", "Pass --force to confirm.")
        raise typer.Exit(1)

    try:
        cfg = get_database_config()
        asyncio.run(drop_all_tables(dialect_of(cfg["type"])))
    except Exception as exc:
        _echo_db_error(exc)
        raise typer.Exit(1)

    typer.echo("All tables dropped.")

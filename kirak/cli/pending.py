# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
The migration files a database has not applied yet, as a deploy target applies them (kirak
migration-pending). The target reads which versions its database has applied, and their checksums;
this reads the project's folder and no database, so the files are judged by the Kirak the app runs.

    pending_facts(root, "postgresql", {"20261201120000": "<checksum>", ...})
    -> {"pending": [{"version", "name", "checksum", "statements", "drops"}, ...],
        "out_of_order": [versions]}, problems

Deploying an older version on purpose (a rollback, or a redeploy after a failed deploy), the target adds the
baseline: the models_snapshot.json of the version whose files are exactly those the database applied.
A database ahead of the folder is then accepted when the folder's models fit that schema. Tables and columns only the newer
version has are fine: the older code does not use them.

A target applies every pending file only when there is no problem:

    models_not_migrated / no_snapshot   a model change has no migration (makemigrations --check)
    migration_modified                  an applied file changed since the database applied it
    migrations_behind                   the database applied a version the folder lacks
    older_version_unfit                 the same, with a baseline: the models do not fit the newer schema
    migration_needs_review              a pending file still has its "-- kirak: needs review" line
    migration_statement_refused         a pending file has transaction control or a psql command
    migration_unreadable                a pending file has no block for dialect, or a quote left open
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from kirak.catalog.project import MIGRATION_MODIFIED
from kirak.cli import output
from kirak.cli.diff import _STRICT_FIELD_KEYS, _refused_changes
from kirak.cli.migration_diff import REVIEW_LINE, _check_facts, _load_project_models
from kirak.cli.runner import _check_migration_file, _file_checksum, _migration_files, migration_version
from kirak.core.problems import CommandError, Problem, error
from kirak.core.utils.ids import stored_id_types

MIGRATIONS_BEHIND = "migrations_behind"
OLDER_VERSION_UNFIT = "older_version_unfit"
MIGRATION_NEEDS_REVIEW = "migration_needs_review"
_REVIEW_HEADER = f"-- {REVIEW_LINE}"
# The header line makemigrations writes for each drop: "-- + DROP: posts.status" (a column) or
# "-- + DROP: old_table" (a table).
_DROP_RE = re.compile(r"^-- \+ DROP: (\S+)\s*$", re.MULTILINE)


def declared_drops(content: str) -> List[str]:
    """The drops a migration's header names, as makemigrations --dry-run names them: "column
    posts.status", "table old_table". A drop written by hand without its header line is not here."""
    return [f"column {name}" if "." in name else f"table {name}" for name in _DROP_RE.findall(content)]


def pending_facts(root: Path, dialect: str, applied: Dict[str, str],
                  baseline: Optional[Dict[str, Any]] = None) -> output.Result:
    """applied: version -> checksum of every file the database has applied. The pending files come
    in version order; out_of_order names those older than the newest applied version (rule 6: they
    are applied, with a warning). baseline: the models of the schema the database has, for an older version."""
    files = {migration_version(path): path for path in _migration_files(root / "migrations")}
    behind = sorted(version for version in applied if version not in files)
    if behind and baseline is not None:
        # Not _check_facts: the schema is the baseline's, not the one the folder's own snapshot describes.
        problems = _unfit(stored_id_types(baseline), _load_project_models(root))
    else:
        _, problems = _check_facts(root)
    if behind and baseline is None:
        problems.append(error(
            MIGRATIONS_BEHIND, f"The database has applied {', '.join(behind)}, which migrations/ does not have.",
            "migrations/", hint="Deploy from a folder that has every migration the database applied: pull first."))
    newest = max(applied, default="")
    pending: List[Dict[str, Any]] = []
    for version, path in files.items():
        content = path.read_text(encoding="utf-8")
        if version not in applied:
            entry = _pending_entry(version, path, content, dialect, problems)
            if entry is not None:
                pending.append(entry)
            continue
        if _file_checksum(content) != applied[version]:
            problems.append(error(
                MIGRATION_MODIFIED, f"{path.name} was edited after the database applied it.", _file(path),
                hint="Put it back as it was applied (for example with git), and write the change as a new migration."))
    out_of_order = [entry["version"] for entry in pending if entry["version"] < newest]
    return {"pending": pending, "out_of_order": out_of_order}, problems


def _unfit(baseline: Dict[str, Any], models: Dict[str, Any]) -> List[Problem]:
    """What the older version's models need that the newer schema does not have, or has differently."""
    found = []
    for name, model in models.items():
        if name not in baseline:
            found.append(f"{name}: the database no longer has this table")
            continue
        kept = baseline[name].get("schema") or {}
        found.extend(f"{name}.{field}: the database no longer has this column"
                     for field in model.get("schema") or {} if field not in kept)
    found.extend(_refused_changes(models, baseline, _STRICT_FIELD_KEYS))
    return [error(OLDER_VERSION_UNFIT, f"This version does not fit the newer database. {change}.", "migrations/",
                  hint="Deploy a version made after that change, or put back what it needs in a new version.")
            for change in found]


def _pending_entry(version: str, path: Path, content: str, dialect: str,
                   problems: List[Problem]) -> Optional[Dict[str, Any]]:
    if _REVIEW_HEADER in (line.strip() for line in content.splitlines()):
        problems.append(error(
            MIGRATION_NEEDS_REVIEW, f"{path.name} still has commented SQL to finish ('{_REVIEW_HEADER}').",
            _file(path), hint="Finish its SQL, then delete that line."))
        return None
    try:
        statements = _check_migration_file(path.name, content, dialect)
    except CommandError as exc:
        problems.append(error(exc.code, str(exc), _file(path), hint=exc.hint))
        return None
    return {"version": version, "name": path.stem, "checksum": _file_checksum(content),
            "statements": statements, "drops": declared_drops(content)}


def _file(path: Path) -> str:
    return f"migrations/{path.name}"

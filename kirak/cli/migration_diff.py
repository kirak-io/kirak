# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
What the next migration would contain: the project's models against migrations/models_snapshot.json.
Reads the project's files only; no file written, no database access.

`kirak validate` runs this on every check, so it must stay cheap to import: no asyncio, no database
driver, no deploy client and no command module (tests/test_cli/test_lazy_commands.py).
"""

from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from kirak.catalog.project import INVALID_JSON, model_files, models_candidates, models_location, read_manifest
from kirak.cli import output
from kirak.cli.ddl import DIALECTS, generate_table_rebuild
from kirak.cli.diff import (_REVIEW_NOTE, _STRICT_FIELD_KEYS, _drops, _rebuilds, _refused_changes, compute_diff,
                            id_type_refusals, kirak_refusals)
from kirak.cli.project import require_project_root
from kirak.cli.renames import applied as apply_renames, resolve as resolve_renames, stripped as strip_renames
from kirak.cli.sql_split import _extract_block
from kirak.core.builtin_models import PACKAGE_DIR, load_builtin_models
from kirak.core.problems import WARNING, CommandError, Problem, error, warning
from kirak.core.utils.ids import stored_id_types, with_id_types
from kirak.schemas import strip_schema_key

NO_SNAPSHOT = "no_snapshot"
UNSAFE_CHANGE = "unsafe_change"
MODELS_NOT_MIGRATED = "models_not_migrated"
MIGRATIONS_NOT_CHECKED = "migrations_not_checked"
_NO_SNAPSHOT_MESSAGE = ("migrations/ has migration files but no models_snapshot.json. Restore the snapshot (for example"
                        " with git): without it the next migration would create every table again.")

# The header line of a --review migration: it has commented SQL still to finish. A deploy refuses
# a file that has it, so the developer deletes it once the SQL is complete.
REVIEW_LINE = "kirak: needs review"
_DROP_NOTE = "+ DROP: "
# compute_diff's notes for the drops it writes commented; strict mode writes them as SQL.
_COMMENTED_DROP_NOTES = ("- REMOVED TABLE:", "- REMOVED FIELD:")
_STRICT_FIX = (" A migration cannot apply this safely to the rows already in the table. Change the model, or run"
               " `kirak db makemigrations --review` to write it as commented SQL to finish by hand.")

SNAPSHOT_UNMERGED = "snapshot_unmerged"
_SNAPSHOT_FILE = "migrations/models_snapshot.json"
# How git starts a conflict in a file it merged as text
_CONFLICT_MARKER = "<<<<<<<"


def _project_root() -> Path:
    return Path.cwd()


def _load_project_models(root: Optional[Path] = None) -> Dict[str, Any]:
    """
    Load all models for the project at root (default: the current project), lowest to highest priority:
    1. Developer models, from the place every tool reads them (catalog models_location):
       models/<name>.json (one model per file, named by the file), a whole
       models/models.json, or a whole models.json at the project root
    2. Kirak's own tables -- core, enabled modules, then auth -- from
       kirak.core.builtin_models, the list the runtime uses too
    Every model has its id_type written out, as the snapshot keeps it.
    """
    root = root or _project_root()
    all_models: Dict[str, Any] = {}
    location = models_location(root)
    if location is not None and location.is_dir():
        for f in model_files(location):
            all_models[f.stem] = strip_schema_key(json.loads(f.read_text(encoding="utf-8-sig")))
    elif location is not None:
        all_models.update(strip_schema_key(json.loads(location.read_text(encoding="utf-8-sig"))))
    _warn_about_models(root, location, all_models)

    # Kirak's own tables (core, enabled modules, auth) override developer models,
    # from the same list the runtime uses, for the modules the app enables: kirak.local.json
    # merged over kirak.json.
    all_models.update(load_builtin_models(_enabled_modules(root), all_models))

    return with_id_types(all_models)


def _enabled_modules(root: Path) -> List[str]:
    if not (root / "kirak.json").exists():
        return []
    problems: list = []
    manifest_data = read_manifest(root, problems)
    if problems:
        raise ValueError("; ".join(problem.message for problem in problems))
    return manifest_data.get("modules", [])


def _warn_about_models(root: Path, location: Optional[Path], app_models: Dict[str, Any]) -> None:
    """Say which models were read when that can differ from what the app loads: the app reads
    the models_path given to create_kirak_app, which this command cannot see."""
    ignored = [path for path in models_candidates(root) if path != location]
    if ignored:
        names = ", ".join(path.relative_to(root).as_posix() + ("/" if path.is_dir() else "") for path in ignored)
        output.warn_line(f"read the models in {location.relative_to(root).as_posix()}"
                         f"{'/' if location.is_dir() else ''} and ignored {names}. Keep one place for models.")
    if not app_models:
        output.warn_line("no app models found (models/<name>.json, models/models.json or models.json); only "
                         "Kirak's own tables are included. If the app's models_path points elsewhere, move the models there.")


def _snapshot_path(root: Optional[Path] = None) -> Path:
    return (root or _project_root()) / "migrations" / "models_snapshot.json"


def _read_snapshot(path: Path) -> Dict[str, Any]:
    text = path.read_text(encoding="utf-8-sig")
    if any(line.startswith(_CONFLICT_MARKER) for line in text.splitlines()):
        raise CommandError(SNAPSHOT_UNMERGED, f"{_SNAPSHOT_FILE} has an unresolved git merge conflict.",
                           hint="Merge it as data, not by hand; then git add it and finish the merge.",
                           next="kirak db makemigrations --merge")
    try:
        return json.loads(text)
    except ValueError as exc:
        raise CommandError(INVALID_JSON, f"{_SNAPSHOT_FILE} is not valid JSON: {exc}",
                           hint="Restore it, for example with git: Kirak writes this file.") from exc


_BUILTIN_MIGRATIONS_DIR = PACKAGE_DIR / "core" / "builtin_migrations"
_DATA_STEP_RE = re.compile(r"^-- \+ DATA STEP: (\S+)", re.MULTILINE)


def _applied_data_steps(migrations_dir: Path) -> Set[str]:
    """The data steps already in migrations/: each migration that holds one names it in its header."""
    applied: Set[str] = set()
    for path in migrations_dir.glob("[0-9]*.sql"):
        applied.update(_DATA_STEP_RE.findall(path.read_text(encoding="utf-8")))
    return applied


def _data_steps(old_models: Dict[str, Any], new_models: Dict[str, Any], kirak_models: Dict[str, Any],
                migrations_dir: Path) -> List[Tuple[str, Path]]:
    """The data steps this diff brings in: each file of builtin_migrations/<model>/ for a Kirak table
    that changed, unless migrations/ already has it. A table new in this diff has no rows to move."""
    applied = _applied_data_steps(migrations_dir)
    steps: List[Tuple[str, Path]] = []
    for model_name, new_cfg in new_models.items():
        old_cfg = old_models.get(model_name)
        if model_name not in kirak_models or old_cfg is None or old_cfg == new_cfg:
            continue
        for path in sorted((_BUILTIN_MIGRATIONS_DIR / model_name).glob("*.sql")):
            step = f"{model_name}/{path.stem}"
            if step not in applied:
                steps.append((step, path))
    return steps


def _with_data_steps(statements: List[str], data: List[str]) -> List[str]:
    """The data steps run after the active statements and before the commented ones, so a column
    they read is dropped only once the user uncomments that drop, after the data has moved."""
    if not data:
        return statements
    active = [statement for statement in statements if not statement.startswith("--")]
    commented = [statement for statement in statements if statement.startswith("--")]
    return [*active, *data, *commented]


def _is_commented(statement: str) -> bool:
    return statement.lstrip().startswith("--")


def _strict_statements(old_models: Dict[str, Any], baseline: Dict[str, Any], new_models: Dict[str, Any],
                       dialect: str, data: List[str]) -> List[str]:
    """The schema changes, then the data steps, then the drops, so a step can write a new column
    and still read one that goes. compute_diff comments only drops and the changes strict mode
    refuses, so leaving its commented statements out loses nothing.

    SQLite drops a column by rebuilding its table: its DROP COLUMN fails on an indexed or unique
    column. Strict mode refuses changed columns, so a rebuild only drops: new columns are added
    before it, like on the other dialects, and it copies every column the new model keeps."""
    rebuilds = _rebuilds(baseline, new_models, dialect)
    changes = [s for s in compute_diff(old_models, new_models, dialect)[0] if not _is_commented(s)]
    rebuilt = [generate_table_rebuild(name, new_models[name], dialect) for name in sorted(rebuilds)]
    drops = [f"{statement};" for _, statement in _drops(baseline, new_models, dialect, rebuilds) if statement]
    return [*changes, *data, *rebuilt, *drops]


def _strict_notes(notes: List[str], baseline: Dict[str, Any], new_models: Dict[str, Any]) -> List[str]:
    # Strict mode refuses what compute_diff marks for review, so its notes drop that suffix.
    kept = [note.replace(f" {_REVIEW_NOTE}", "") for note in notes if not note.startswith(_COMMENTED_DROP_NOTES)]
    for name, reasons in sorted(_rebuilds(baseline, new_models, "sqlite").items()):
        table = new_models[name].get("table") or name
        kept.append(f"~ TABLE REBUILT (SQLite): {table} ({'; '.join(reasons)}): the new table is created, the rows"
                    " copied, the old table dropped and the new one renamed")
    return kept


def _diff(review: bool = False, root: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """The SQL makemigrations would generate: no file written, no database access.
    With no snapshot and no migration file it is the first migration, which creates every table;
    None when migration files exist without their snapshot. Strict (the default) writes only SQL
    that runs as written, drops included, and refuses the rest; review writes those as commented SQL."""
    root = root or _project_root()
    snapshot_path = _snapshot_path(root)
    initial = not snapshot_path.exists()
    if initial and any(snapshot_path.parent.glob("[0-9]*.sql")):
        return None
    old_models: Dict[str, Any] = (
        {} if initial else stored_id_types(_read_snapshot(snapshot_path)))
    new_models = _load_project_models(root)
    kirak_models = load_builtin_models(_enabled_modules(root), new_models)
    steps = _data_steps(old_models, new_models, kirak_models, snapshot_path.parent)
    data = {
        dialect: [_extract_block(path.read_text(encoding="utf-8"), dialect) for _, path in steps]
        for dialect in DIALECTS
    }
    moves, rename_problems = resolve_renames(old_models, new_models)
    baseline = apply_renames(old_models, moves)
    problems = (rename_problems + id_type_refusals(old_models, new_models)
                + kirak_refusals(old_models, new_models, kirak_models))
    if not review and not problems:
        # Only once the refusals above are fixed: they name some of the same changes, better.
        problems = [problem + "." + _STRICT_FIX
                    for problem in _refused_changes(baseline, new_models, _STRICT_FIELD_KEYS)]
    drops = [description for description, _ in _drops(baseline, new_models, "mysql")]
    _, notes = compute_diff(old_models, new_models, "mysql")
    if review:
        diffs = {dialect: compute_diff(old_models, new_models, dialect)[0] for dialect in DIALECTS}
        statements = {dialect: _with_data_steps(diffs[dialect], data[dialect]) for dialect in DIALECTS}
        if any(_is_commented(statement) for diff in diffs.values() for statement in diff):
            notes = [REVIEW_LINE, *notes]
    else:
        statements = {dialect: _strict_statements(old_models, baseline, new_models, dialect, data[dialect])
                      for dialect in DIALECTS}
        notes = _strict_notes(notes, baseline, new_models)
    return {
        "changes": any(statements.values()),
        **statements,
        "notes": [*notes, *(f"+ DATA STEP: {step}" for step, _ in steps),
                  # "column posts.status" -> "+ DROP: posts.status"
                  *(_DROP_NOTE + drop.split(" ", 1)[1] for drop in drops)],
        "drops": drops,
        "initial": initial,
        # The snapshot records the columns the database now has, not how they were named before.
        "models": strip_renames(new_models),
        "problems": problems,
    }


def _check_facts(root: Optional[Path] = None) -> output.Result:
    """Whether every model change has a migration: what makemigrations would write, drop and refuse.
    No file written, no database access. root: the project's folder (default: the current project)."""
    if root is None:
        require_project_root()
    diff = _diff(root=root)
    if diff is None:
        return None, [error(NO_SNAPSHOT, _NO_SNAPSHOT_MESSAGE, "migrations/models_snapshot.json")]
    migrated = not (diff["changes"] or diff["problems"])
    data = {"migrated": migrated, "notes": diff["notes"], "drops": diff["drops"], "refused": diff["problems"]}
    if migrated:
        return data, []
    if diff["problems"]:
        hint = "Fix the refused changes, then run `kirak db makemigrations`."
    elif diff["drops"]:
        hint = "Run `kirak db makemigrations --allow-data-loss`: the migration drops tables or columns."
    else:
        hint = "Run `kirak db makemigrations`."
    return data, [error(MODELS_NOT_MIGRATED, "The models have changes no migration covers yet.",
                        "migrations/models_snapshot.json", hint=hint)]


def unmigrated_warnings(root: Path, find_cause: str = "kirak validate") -> List[Problem]:
    """The model changes no migration covers, as warnings for kirak db status and kirak validate: kirak deploy
    refuses them before the upload. A check that cannot run is a warning too: what those commands report does not
    depend on it. find_cause: the command to run next when the failure names none."""
    try:
        _data, problems = _check_facts(root)
    except Exception as exc:
        known = isinstance(exc, CommandError)
        return [warning(MIGRATIONS_NOT_CHECKED, f"The models were not checked for changes without a migration: {exc}",
                        hint=exc.hint if known else "", next=exc.next if known else find_cause)]
    return [dataclasses.replace(p, severity=WARNING) for p in problems]

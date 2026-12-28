# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Snapshot diff engine -- computes ALTER TABLE statements between two model snapshots.

compute_diff writes drops (DROP COLUMN, DROP TABLE) and changed fields (type, length, required,
default, unique) as commented SQL: what `makemigrations --review` writes for a person to finish.
A changed field is never left out, or the snapshot would record a change the database never got.
Strict generation (commands/db.py) leaves the commented statements out: it refuses the changed
fields (_refused_changes) and writes the drops itself (_drops, _rebuilds) once they are confirmed.
Dropping a UNIQUE or an index loses no data, so it is applied.

A field's "renamed_from" (renames.py) is read first: the column is renamed, keeping its data,
and the rest of the diff runs against a snapshot in which it already has its new name.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterable, List, Tuple

from kirak.core.builtin_models import APP_DERIVED_FIELDS
from kirak.core.utils.ids import UUID4, is_uuid_id

from . import renames
from .ddl import _IMPLICIT, _default_clause, generate_create_table, quote_ident, resolve_sql_type

# Field settings that change the column definition (type is reported on its own).
_COLUMN_KEYS = ("max_length", "precision", "scale", "required", "default")
_REVIEW = "  -- REVIEW: uncomment to apply"
_REVIEW_NOTE = "(commented ALTER -- review it, then uncomment)"
# PostgreSQL cuts identifiers to 63 bytes, so a generated constraint name is cut the same way.
_PG_NAME_MAX = 63


def _setting(field: Dict[str, Any], key: str) -> Any:
    if key in ("required", "unique"):
        return bool(field.get(key))
    return field.get(key)


def _field_unique_name(table: str, fname: str, dialect: str) -> str:
    """The name of a field's inline UNIQUE, as CREATE TABLE and ADD COLUMN give it: MySQL names
    the index after the column, PostgreSQL names the constraint <table>_<column>_key."""
    if dialect == "mysql":
        return fname
    return f"{table}_{fname}_key"[:_PG_NAME_MAX]


def _drop_index(table: str, name: str, dialect: str) -> str:
    if dialect == "mysql":
        return f"DROP INDEX {quote_ident(name, dialect)} ON {quote_ident(table, dialect)};"
    return f"DROP INDEX {quote_ident(name, dialect)};"


def _drop_field_unique(table: str, fname: str, dialect: str) -> List[str]:
    table_q = quote_ident(table, dialect)
    if dialect == "sqlite":
        return [
            f"-- SQLite cannot drop the UNIQUE on {table_q}.{quote_ident(fname, dialect)} in place. Rebuild"
            " the table without it (https://www.sqlite.org/lang_altertable.html)."
        ]
    name_q = quote_ident(_field_unique_name(table, fname, dialect), dialect)
    if dialect == "mysql":
        return [f"ALTER TABLE {table_q} DROP INDEX {name_q};"]
    return [f"ALTER TABLE {table_q} DROP CONSTRAINT {name_q};"]


def _add_field_unique(table: str, fname: str, dialect: str) -> List[str]:
    table_q = quote_ident(table, dialect)
    column_q = quote_ident(fname, dialect)
    if dialect == "sqlite":
        index_q = quote_ident(f"uq_{table}_{fname}", dialect)
        return [f"-- CREATE UNIQUE INDEX {index_q} ON {table_q} ({column_q});{_REVIEW} (fails while duplicates exist)"]
    return [f"-- ALTER TABLE {table_q} ADD UNIQUE ({column_q});{_REVIEW} (fails while duplicates exist)"]


def _rename_columns(model_name: str, table: str, old_cfg: Dict[str, Any], columns: Dict[str, str],
                    dialect: str) -> Tuple[List[str], List[str]]:
    """RENAME COLUMN for each renamed column of one model, with the UNIQUE the column owns.

    SQLite needs nothing further: a unique field's UNIQUE is an unnamed table constraint, which
    RENAME COLUMN rewrites, and the uq_ index of a column added later keeps working under its old
    name. MySQL and PostgreSQL name that index and constraint after the column and
    _drop_field_unique targets the name later, so it is renamed along with the column.
    """
    table_q = quote_ident(table, dialect)
    old_schema = old_cfg.get("schema") or {}
    stmts: List[str] = []
    notes: List[str] = []
    for new_name, old_name in sorted(columns.items()):
        stmts.append(
            f"ALTER TABLE {table_q} RENAME COLUMN {quote_ident(old_name, dialect)}"
            f" TO {quote_ident(new_name, dialect)};"
        )
        notes.append(f"~ RENAMED FIELD: {model_name}.{old_name} -> {new_name} (the column keeps its data)")
        if not _setting(old_schema.get(old_name) or {}, "unique"):
            continue
        before_q = quote_ident(_field_unique_name(table, old_name, dialect), dialect)
        after_q = quote_ident(_field_unique_name(table, new_name, dialect), dialect)
        if dialect == "mysql":
            stmts.append(f"ALTER TABLE {table_q} RENAME INDEX {before_q} TO {after_q};")
        elif dialect == "postgresql":
            stmts.append(f"ALTER TABLE {table_q} RENAME CONSTRAINT {before_q} TO {after_q};")
    return stmts, notes


def _column_alter(table_q: str, fname: str, old: Dict[str, Any], new: Dict[str, Any], dialect: str) -> List[str]:
    """The commented ALTERs that bring a column from the old field definition to the new one."""
    column_q = quote_ident(fname, dialect)
    sql_type = resolve_sql_type(new, dialect)
    if dialect == "mysql":
        null_part = " NOT NULL" if new.get("required") else ""
        return [f"-- ALTER TABLE {table_q} MODIFY COLUMN {column_q} {sql_type}{null_part}{_default_clause(new, dialect)};{_REVIEW}"]
    if dialect == "sqlite":
        null_part = " NOT NULL" if new.get("required") else ""
        return [
            f"-- SQLite cannot change {table_q}.{column_q} in place. Rebuild the table with the column as"
            f" {column_q} {sql_type}{null_part}{_default_clause(new, dialect)}: create the new table, copy"
            " the rows, drop the old table, rename the new one (https://www.sqlite.org/lang_altertable.html)."
        ]
    alters = []
    if resolve_sql_type(old, dialect) != sql_type:
        alters.append(f"ALTER COLUMN {column_q} TYPE {sql_type}")
    if _setting(old, "required") != _setting(new, "required"):
        alters.append(f"ALTER COLUMN {column_q} {'SET' if new.get('required') else 'DROP'} NOT NULL")
    if _default_clause(old, dialect) != _default_clause(new, dialect):
        default = _default_clause(new, dialect).strip()
        alters.append(f"ALTER COLUMN {column_q} SET {default}" if default else f"ALTER COLUMN {column_q} DROP DEFAULT")
    return [f"-- ALTER TABLE {table_q} {alter};{_REVIEW}" for alter in alters]


def _changed_field(model_name: str, table: str, fname: str, old: Dict[str, Any], new: Dict[str, Any],
                   dialect: str) -> Tuple[List[str], List[str]]:
    table_q = quote_ident(table, dialect)
    stmts: List[str] = []
    notes: List[str] = []
    old_type, new_type = old.get("type", "string"), new.get("type", "string")
    if old_type != new_type:
        notes.append(f"~ TYPE CHANGED: {model_name}.{fname}: {old_type} -> {new_type} {_REVIEW_NOTE}")
    changed = [k for k in _COLUMN_KEYS if _setting(old, k) != _setting(new, k)]
    if changed:
        details = ", ".join(f"{k} {json.dumps(_setting(old, k))} -> {json.dumps(_setting(new, k))}" for k in changed)
        notes.append(f"~ CHANGED: {model_name}.{fname}: {details} {_REVIEW_NOTE}")
    if old_type != new_type or changed:
        stmts.extend(_column_alter(table_q, fname, old, new, dialect))
    if _setting(old, "unique") and not _setting(new, "unique"):
        notes.append(f"~ CHANGED: {model_name}.{fname}: unique true -> false")
        stmts.extend(_drop_field_unique(table, fname, dialect))
    elif _setting(new, "unique") and not _setting(old, "unique"):
        notes.append(f"~ CHANGED: {model_name}.{fname}: unique false -> true {_REVIEW_NOTE}")
        stmts.extend(_add_field_unique(table, fname, dialect))
    return stmts, notes


def _diff_indexes(
    model_name: str,
    table: str,
    old_cfg: Dict[str, Any],
    new_cfg: Dict[str, Any],
    dialect: str,
) -> Tuple[List[str], List[str]]:
    stmts: List[str] = []
    notes: List[str] = []
    table_q = quote_ident(table, dialect)

    def _key(entry: Dict[str, Any]) -> tuple:
        return tuple(entry.get("columns") or [])

    old_idx = {_key(e): e for e in (old_cfg.get("indexes") or []) if _key(e)}
    new_idx = {_key(e): e for e in (new_cfg.get("indexes") or []) if _key(e)}

    for cols, entry in new_idx.items():
        col_names = "_".join(cols)
        cols_q = ", ".join(quote_ident(c, dialect) for c in cols)
        if cols not in old_idx:
            if entry.get("unique"):
                idx_q = quote_ident(f"uq_{table}_{col_names}", dialect)
                notes.append(f"~ NEW UNIQUE INDEX: {model_name} ({', '.join(cols)}) {_REVIEW_NOTE}")
                stmts.append(
                    f"-- CREATE UNIQUE INDEX {idx_q} ON {table_q} ({cols_q});"
                    f"{_REVIEW} (fails while duplicates exist)"
                )
            else:
                idx_q = quote_ident(f"idx_{table}_{col_names}", dialect)
                notes.append(f"+ NEW INDEX: {model_name} ({', '.join(cols)})")
                stmts.append(f"CREATE INDEX {idx_q} ON {table_q} ({cols_q});")
        else:
            old_unique = bool(old_idx[cols].get("unique"))
            new_unique = bool(entry.get("unique"))
            if old_unique != new_unique:
                col_names = "_".join(cols)
                cols_q = ", ".join(quote_ident(c, dialect) for c in cols)
                if old_unique:
                    new_idx_q = quote_ident(f"idx_{table}_{col_names}", dialect)
                    notes.append(f"~ CHANGED INDEX: {model_name} ({', '.join(cols)}): unique true -> false")
                    stmts.append(_drop_index(table, f"uq_{table}_{col_names}", dialect))
                    stmts.append(f"CREATE INDEX {new_idx_q} ON {table_q} ({cols_q});")
                else:
                    new_idx_q = quote_ident(f"uq_{table}_{col_names}", dialect)
                    notes.append(
                        f"~ CHANGED INDEX: {model_name} ({', '.join(cols)}): unique false -> true"
                        f" {_REVIEW_NOTE}"
                    )
                    stmts.append(
                        f"-- CREATE UNIQUE INDEX {new_idx_q} ON {table_q} ({cols_q});"
                        f"{_REVIEW} (fails while duplicates exist)"
                    )

    for cols, entry in old_idx.items():
        if cols not in new_idx:
            col_names = "_".join(cols)
            prefix = "uq" if entry.get("unique") else "idx"
            idx_name = f"{prefix}_{table}_{col_names}"
            notes.append(f"- REMOVED INDEX: {model_name} ({', '.join(cols)})")
            stmts.append(_drop_index(table, idx_name, dialect))

    return stmts, notes


def compute_diff(
    old_models: Dict[str, Any],
    new_models: Dict[str, Any],
    dialect: str,
) -> Tuple[List[str], List[str]]:
    """
    Return (sql_statements, notes) describing changes from old to new models.

    sql_statements: list of SQL strings to include in the migration file.
    notes: human-readable change summary lines prefixed with +/-/~.

    A renamed column (renames.py) is renamed first, before any table is created or rebuilt, and
    the rest of the diff compares against old_models with the rename already applied.
    """
    stmts: List[str] = []
    notes: List[str] = []

    moves, _ = renames.resolve(old_models, new_models)
    for model_name in sorted(moves):
        table = new_models[model_name].get("table") or model_name
        move_stmts, move_notes = _rename_columns(
            model_name, table, old_models[model_name], moves[model_name], dialect)
        stmts.extend(move_stmts)
        notes.extend(move_notes)
    old_models = renames.applied(old_models, moves)

    # New models -> CREATE TABLE
    for model_name, model_config in new_models.items():
        if model_name not in old_models:
            stmts.append(generate_create_table(model_name, model_config, dialect))
            notes.append(f"+ NEW TABLE: {model_name}")

    # Removed models -> commented DROP TABLE
    for model_name, old_cfg in old_models.items():
        if model_name not in new_models:
            table = old_cfg.get("table") or model_name
            stmts.append(
                f"-- DROP TABLE IF EXISTS {quote_ident(table, dialect)};"
                "  -- DESTRUCTIVE: uncomment to apply"
            )
            notes.append(f"- REMOVED TABLE: {model_name} (commented out -- must be applied manually)")

    # Field-level diffs within existing models
    for model_name in new_models:
        if model_name not in old_models:
            continue

        new_cfg = new_models[model_name]
        old_cfg = old_models[model_name]
        table = new_cfg.get("table") or model_name
        table_q = quote_ident(table, dialect)

        new_schema: Dict[str, Any] = {
            k: v
            for k, v in (new_cfg.get("schema") or {}).items()
            if k not in _IMPLICIT
        }
        old_schema: Dict[str, Any] = {
            k: v
            for k, v in (old_cfg.get("schema") or {}).items()
            if k not in _IMPLICIT
        }

        # New fields -> ADD COLUMN
        for fname, fcfg in new_schema.items():
            if fname in old_schema:
                continue
            sql_type = resolve_sql_type(fcfg, dialect)
            null_part = " NOT NULL" if fcfg.get("required") else ""
            default_part = _default_clause(fcfg, dialect)
            # SQLite cannot add a UNIQUE column, so it gets a unique index; the others get the
            # inline UNIQUE that _field_unique_name expects.
            unique_part = " UNIQUE" if fcfg.get("unique") and dialect != "sqlite" else ""
            stmts.append(
                f"ALTER TABLE {table_q} ADD COLUMN {quote_ident(fname, dialect)}"
                f" {sql_type}{null_part}{default_part}{unique_part};"
            )
            if fcfg.get("unique") and dialect == "sqlite":
                index_q = quote_ident(f"uq_{table}_{fname}", dialect)
                stmts.append(
                    f"CREATE UNIQUE INDEX {index_q} ON {table_q}"
                    f" ({quote_ident(fname, dialect)});"
                )
            notes.append(f"+ NEW FIELD: {model_name}.{fname}")
            if fcfg.get("required") and fcfg.get("default") is None:
                notes.append(
                    f"! REQUIRED WITHOUT DEFAULT: {model_name}.{fname}: rows already in the table get an empty "
                    "value on MySQL, PostgreSQL refuses the ALTER while the table has rows, and SQLite refuses it "
                    "always. Give the field a default."
                )

        # Removed fields -> commented DROP COLUMN
        for fname in old_schema:
            if fname not in new_schema:
                stmts.append(
                    f"-- ALTER TABLE {table_q} DROP COLUMN {quote_ident(fname, dialect)};"
                    "  -- DESTRUCTIVE: uncomment to apply"
                )
                notes.append(f"- REMOVED FIELD: {model_name}.{fname} (commented out)")

        # Changed fields -> commented ALTERs to review
        for fname in new_schema:
            if fname not in old_schema:
                continue
            field_stmts, field_notes = _changed_field(model_name, table, fname, old_schema[fname], new_schema[fname], dialect)
            stmts.extend(field_stmts)
            notes.extend(field_notes)

        # Model-level index changes
        idx_stmts, idx_notes = _diff_indexes(model_name, table, old_cfg, new_cfg, dialect)
        stmts.extend(idx_stmts)
        notes.extend(idx_notes)

    return stmts, notes


def _own_fields(model_config: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in (model_config.get("schema") or {}).items() if k not in _IMPLICIT}


def destructive_changes(old_models: Dict[str, Any], new_models: Dict[str, Any]) -> List[Dict[str, str]]:
    """The changes from old to new models that drop data: a removed model, a model that now points
    at another table (the old table is left behind), and a removed field. A renamed field is a
    removed field plus a new one. compute_diff writes the same changes as commented SQL."""
    changes: List[Dict[str, str]] = []
    for model_name, old_cfg in old_models.items():
        old_table = old_cfg.get("table") or model_name
        new_cfg = new_models.get(model_name)
        if new_cfg is None or (new_cfg.get("table") or model_name) != old_table:
            changes.append({"type": "drop_table", "model": model_name, "table": old_table})
            continue
        for field in _own_fields(old_cfg):
            if field not in _own_fields(new_cfg):
                changes.append({"type": "drop_column", "model": model_name, "table": old_table, "field": field})
    return changes


def kirak_refusals(old_models: Dict[str, Any], new_models: Dict[str, Any], kirak_models: Iterable[str]) -> List[str]:
    """The changes to Kirak's own tables that makemigrations refuses. A new required field is added
    to the rows already in the table, so it needs a default: MySQL would fill an empty value,
    PostgreSQL refuses while the table has rows, and SQLite always refuses. A field whose type
    comes from the app's models (APP_DERIVED_FIELDS) may not change type or shrink, even on an
    empty table: a change in the app's models must not alter a Kirak table behind its back. Kirak's
    own deliberate type changes to its tables still get compute_diff's commented ALTER. An app's
    own tables only get a note from compute_diff, since the app knows its data."""
    kirak = set(kirak_models)
    problems: List[str] = []
    for model_name, new_cfg in new_models.items():
        old_cfg = old_models.get(model_name)
        if model_name not in kirak or old_cfg is None:
            continue
        table = new_cfg.get("table") or model_name
        old_fields = _own_fields(old_cfg)
        for fname, fcfg in _own_fields(new_cfg).items():
            if fname not in old_fields:
                if fcfg.get("required") and fcfg.get("default") is None:
                    problems.append(f"{model_name}.{fname}: a new required field on a Kirak table needs a default")
                continue
            if (model_name, fname) in APP_DERIVED_FIELDS:
                problems.extend(_app_derived_refusals(model_name, fname, table, old_fields[fname], fcfg))
    return problems


def id_type_refusals(old_models: Dict[str, Any], new_models: Dict[str, Any]) -> List[str]:
    """The models whose id moves between integer and UUID: the primary key and every column
    pointing at it would have to be rewritten, which no ALTER does. Both sets must have their
    id_type written out (ids.with_id_types / stored_id_types). Moving between the two UUID kinds
    is fine: they share one column type."""
    problems: List[str] = []
    for model_name, new_cfg in new_models.items():
        old_cfg = old_models.get(model_name)
        if old_cfg is None or is_uuid_id(old_cfg) == is_uuid_id(new_cfg):
            continue
        problems.append(
            f"{model_name}: id_type changed from {old_cfg['id_type']!r} to {new_cfg['id_type']!r}; a table's id"
            f" cannot change between integer and UUID. To keep the table, set \"id_type\": \"{old_cfg['id_type']}\""
            " in the model (Kirak's own tables cannot be kept). Or, in development, run `kirak db reset --force`,"
            " delete migrations/ and run `kirak db makemigrations` and `kirak db migrate`."
        )
    return problems


_APP_DERIVED_ADVICE = (
    " Keep the app's old column type, or in development run `kirak db reset --force`,"
    " delete migrations/ and run `kirak db makemigrations` and `kirak db migrate`."
)


def _app_derived_refusals(model_name: str, fname: str, table: str, old_cfg: Dict[str, Any],
                          new_cfg: Dict[str, Any]) -> List[str]:
    """A changed type, or a shorter max_length (it would cut values already stored), on a Kirak
    field that takes its type from the app's models."""
    old_type, new_type = old_cfg.get("type", "string"), new_cfg.get("type", "string")
    if old_type != new_type:
        return [f"{model_name}.{fname} on the Kirak table {table} takes its type from the app's models,"
                f" which changed it ({old_type} -> {new_type}); Kirak does not alter it." + _APP_DERIVED_ADVICE]
    old_len, new_len = old_cfg.get("max_length"), new_cfg.get("max_length")
    if isinstance(old_len, int) and isinstance(new_len, int) and new_len < old_len:
        return [f"{model_name}.{fname} on the Kirak table {table} takes its length from the app's models,"
                f" which shortened it ({old_len} -> {new_len}); Kirak does not shorten it." + _APP_DERIVED_ADVICE]
    return []


# Field settings no migration changes in place on every database: MySQL and PostgreSQL refuse to
# change them on rows that exist, and one migration file runs on all three, so strict mode refuses
# a change to any of them, on SQLite too.
_STRICT_FIELD_KEYS = ("type", "required", "default", "unique", "max_length", "precision", "scale")
_MODEL_KEYS = ("table", "soft_delete", "timestamps", "id_type")


def _model_setting(cfg: Dict[str, Any], key: str) -> Any:
    """A model setting as the table sees it: both UUID id kinds are the same column, so a model
    may move between "uuid" and "uuid7" (new rows get the new kind)."""
    if key == "id_type" and is_uuid_id(cfg):
        return UUID4
    return cfg.get(key)


def _schema(config: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in (config.get("schema") or {}).items() if k not in _IMPLICIT}


def _field_setting(cfg: Dict[str, Any], key: str) -> Any:
    if key == "type":
        return cfg.get("type", "string")
    if key in ("required", "unique"):
        return bool(cfg.get(key))
    return cfg.get(key)


def _refused_changes(old: Dict[str, Any], new: Dict[str, Any], field_keys: Iterable[str]) -> List[str]:
    problems = []
    for name, new_cfg in new.items():
        old_cfg = old.get(name)
        if old_cfg is None:
            continue
        for key in _MODEL_KEYS:
            if _model_setting(old_cfg, key) != _model_setting(new_cfg, key):
                problems.append(f"{name}: '{key}' changed from {old_cfg.get(key)!r} to {new_cfg.get(key)!r}")
        old_schema, new_schema = _schema(old_cfg), _schema(new_cfg)
        for fname, fcfg in new_schema.items():
            if fname not in old_schema:
                if fcfg.get("required") and fcfg.get("default") is None:
                    problems.append(f"{name}.{fname}: a new required field needs a default")
                continue
            for key in field_keys:
                before, after = _field_setting(old_schema[fname], key), _field_setting(fcfg, key)
                if before != after:
                    problems.append(f"{name}.{fname}: '{key}' changed from {before!r} to {after!r}")
        for columns in sorted(_unique_indexes(old_cfg) ^ _unique_indexes(new_cfg)):
            problems.append(f"{name}: unique index on ({', '.join(columns)}) added or removed")
    return problems


def _unique_indexes(config: Dict[str, Any]) -> set:
    return {tuple(e["columns"]) for e in config.get("indexes") or [] if e.get("unique") and e.get("columns")}


def _rebuilds(old: Dict[str, Any], new: Dict[str, Any], dialect: str) -> Dict[str, List[str]]:
    """The models whose table a migration rebuilds on SQLite, each with the columns it drops: SQLite's
    DROP COLUMN fails on an indexed or unique column, so a dropped column goes through a rebuild. A
    changed column is not here: strict mode refuses it before anything is generated.

    A renamed column is not here either: it is renamed before the rebuild and `old` already has it
    under its new name (renames.applied), so a rename alone rebuilds nothing.
    """
    if dialect != "sqlite":
        return {}
    rebuilds: Dict[str, List[str]] = {}
    for name, new_cfg in new.items():
        old_cfg = old.get(name)
        if old_cfg is None:
            continue
        new_schema = _schema(new_cfg)
        reasons = [f"{fname} dropped" for fname in _schema(old_cfg) if fname not in new_schema]
        if reasons:
            rebuilds[name] = reasons
    return rebuilds


def _drops(old: Dict[str, Any], new: Dict[str, Any], dialect: str, rebuilt: Iterable[str] = ()) -> List[tuple]:
    """(description, statement) for each table and column the new models remove. A column of a
    rebuilt table gets no statement, because the rebuild leaves it behind; it is still described,
    so dropping it still needs confirming."""
    rebuilding = set(rebuilt)
    drops = []
    for name, old_cfg in old.items():
        table = old_cfg.get("table") or name
        table_q = quote_ident(table, dialect)
        if name not in new:
            drops.append((f"table {table}", f"DROP TABLE IF EXISTS {table_q}"))
            continue
        new_schema = _schema(new[name])
        for fname in _schema(old_cfg):
            if fname in new_schema:
                continue
            if name in rebuilding:
                drops.append((f"column {table}.{fname}", None))
                continue
            drops.append((f"column {table}.{fname}",
                           f"ALTER TABLE {table_q} DROP COLUMN {quote_ident(fname, dialect)}"))
    return drops

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Column renames, read from the models: a field's "renamed_from" names the column it used to be.

The models match fields by name, so without the marker a diff reads a rename as a drop and an
add: the column's data does not follow the name, and the change needs confirming as a drop.
The marker lets a migration apply ALTER TABLE ... RENAME COLUMN instead, on every dialect.

The marker names an old column, not a state, so one model file suits a database at any version
(a developer's SQLite, a tenant's D1, a later PostgreSQL). For each marked field:

    the previous models have    what happens
    ------------------------    --------------------------------------------
    the old name only           the column is renamed, with its data
    the new name already        nothing: that database is already renamed
    neither                     nothing: a new column, added as usual
    both                        refused: either column could hold the data

A marker is therefore safe to leave in the model file for good, and deleting it too early would
make a database that has not been renamed yet drop the old column and add an empty new one.
"renamed_from" may be a list, newest first, for a column renamed more than once; the first name
the database still has wins.

A rename is applied by rewriting the previous model set (`applied`): the caller compares the new
models with a baseline in which the column already has its new name, so every other rule --
dropped columns, changed settings, index and unique-index comparisons, the SQLite table rebuild
-- sees no change and needs no rename of its own. The rename runs before the rest of the
migration, so a table rebuilt in the same migration copies the column under its new name.
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

from kirak.core.model_schemas import RENAMED_FROM, renamed_from as old_names

from .ddl import _IMPLICIT

__all__ = ["RENAMED_FROM", "old_names", "resolve", "applied", "stripped"]


def _own_schema(config: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in (config.get("schema") or {}).items() if k not in _IMPLICIT}


def resolve(previous_models: Dict[str, Any], models: Dict[str, Any]) -> Tuple[Dict[str, Dict[str, str]], List[str]]:
    """({model: {new name: old name}}, problems) for the renames still to apply to a database at
    previous_models. A model the database does not have yet is created whole, so its markers do
    nothing."""
    renames: Dict[str, Dict[str, str]] = {}
    problems: List[str] = []
    for name, config in models.items():
        previous = previous_models.get(name)
        if previous is None:
            continue
        before = _own_schema(previous)
        for new_name, field in _own_schema(config).items():
            if not isinstance(field, dict):
                continue
            source = next((n for n in old_names(field) if n in before), None)
            if source is None:
                continue
            if new_name in before:
                problems.append(
                    f"{name}.{new_name}: '{RENAMED_FROM}' names {source!r}, but the database has both"
                    f" columns: drop or rename one by hand, then deploy"
                )
                continue
            renames.setdefault(name, {})[new_name] = source
    return renames, problems


def applied(previous_models: Dict[str, Any], renames: Dict[str, Dict[str, str]]) -> Dict[str, Any]:
    """previous_models with each rename applied, as the baseline to compare the new models with."""
    if not renames:
        return previous_models
    baseline = dict(previous_models)
    for name, columns in renames.items():
        config = previous_models[name]
        new_for = {old: new for new, old in columns.items()}
        renamed = {**config, "schema": {new_for.get(f, f): cfg for f, cfg in (config.get("schema") or {}).items()}}
        if config.get("indexes"):
            renamed["indexes"] = [
                {**entry, "columns": [new_for.get(c, c) for c in (entry.get("columns") or [])]}
                for entry in config["indexes"]
            ]
        baseline[name] = renamed
    return baseline


def stripped(models: Dict[str, Any]) -> Dict[str, Any]:
    """models without the markers: what a database stores as its model set, so the stored set
    describes the columns the database has and not how they came to be named that way."""
    out: Dict[str, Any] = {}
    for name, config in models.items():
        schema = config.get("schema") or {}
        if not any(isinstance(cfg, dict) and RENAMED_FROM in cfg for cfg in schema.values()):
            out[name] = config
            continue
        out[name] = {**config, "schema": {
            fname: ({k: v for k, v in cfg.items() if k != RENAMED_FROM} if isinstance(cfg, dict) else cfg)
            for fname, cfg in schema.items()
        }}
    return out

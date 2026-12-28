# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Three-way merge of migrations/models_snapshot.json (`kirak db makemigrations --merge`).

Two branches that each add a migration both rewrite the snapshot, and git's line merge conflicts
on edits next to each other. Here the snapshot is merged as data: each field, each index (by its
columns, as diff.py matches them) and each other key of a model is one unit. Each side's snapshot
records what that side's migration files did, so the result records what both sides' files do.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Dict, Hashable, List, Tuple

_MISSING = object()
_CONFLICT = object()


@dataclass(frozen=True)
class Conflict:
    where: str   # "posts.schema.title", "posts.indexes(user_id, title)", "posts.access", "posts"
    ours: str    # what each side did, for people
    theirs: str


def snapshot_text(models: Dict[str, Any]) -> str:
    """The snapshot as it is written: sorted, so two branches' edits are seldom next to each other."""
    return json.dumps(models, indent=2, sort_keys=True) + "\n"


def merge_snapshots(base: Dict[str, Any], ours: Dict[str, Any],
                    theirs: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Conflict]]:
    """(merged models, conflicts). With a conflict the merged models are incomplete: do not write them."""
    merged, changed_twice = _merge_keys(base, ours, theirs)
    conflicts: List[Conflict] = []
    for name in changed_twice:
        if name not in ours or name not in theirs:
            conflicts.append(Conflict(name, *("changed it" if name in side else "removed it" for side in (ours, theirs))))
            continue
        merged[name], model_conflicts = _merge_model(name, base.get(name, {}), ours[name], theirs[name])
        conflicts.extend(model_conflicts)
    return merged, sorted(conflicts, key=lambda conflict: conflict.where)


def _merge_model(name: str, base: Dict[str, Any], ours: Dict[str, Any],
                 theirs: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Conflict]]:
    merged, changed_twice = _merge_keys(base, ours, theirs)
    conflicts: List[Conflict] = []
    for key in changed_twice:
        if key == "schema":
            sides = [side.get(key) or {} for side in (base, ours, theirs)]
            merged[key], fields = _merge_keys(*sides)
            conflicts.extend(_conflict(f"{name}.schema.{field}", field, *sides[1:]) for field in fields)
        elif key == "indexes":
            sides = [_by_columns(side.get(key)) for side in (base, ours, theirs)]
            indexes, columns = _merge_keys(*sides)
            merged[key] = list(indexes.values())
            conflicts.extend(_conflict(f"{name}.indexes({', '.join(c)})", c, *sides[1:]) for c in columns)
        else:
            conflicts.append(_conflict(f"{name}.{key}", key, ours, theirs))
    return merged, conflicts


def _merge_keys(base: Dict[Any, Any], ours: Dict[Any, Any], theirs: Dict[Any, Any]) -> Tuple[Dict[Any, Any], List[Any]]:
    """The keys merged one by one, and the keys both sides changed, differently."""
    merged: Dict[Any, Any] = {}
    changed_twice: List[Any] = []
    for key in dict.fromkeys([*ours, *theirs, *base]):
        value = _merge_value(*(side.get(key, _MISSING) for side in (base, ours, theirs)))
        if value is _CONFLICT:
            changed_twice.append(key)
        elif value is not _MISSING:
            merged[key] = value
    return merged, changed_twice


def _merge_value(base: Any, ours: Any, theirs: Any) -> Any:
    if ours == theirs or theirs == base:
        return ours
    if ours == base:
        return theirs
    return _CONFLICT


def _by_columns(indexes: Any) -> Dict[Tuple[str, ...], Any]:
    return {tuple(entry.get("columns") or []): entry for entry in indexes or []}


def _conflict(where: str, key: Hashable, ours: Dict[Any, Any], theirs: Dict[Any, Any]) -> Conflict:
    return Conflict(where, *(f"has {json.dumps(side[key])}" if key in side else "removed it" for side in (ours, theirs)))

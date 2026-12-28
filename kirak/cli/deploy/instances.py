# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Which of a project's instances a command acts on: the one `--instance` names (by id or name), else the only one.
The list is Studio's (GET /api/deploy/projects/{id}/instances) or .kirak/project.json's, as [{id, name, target}]."""
from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional, Tuple

from kirak.core.problems import CommandError, Problem, error

INSTANCE_REQUIRED = "INSTANCE_REQUIRED"
INSTANCE_NOT_FOUND = "INSTANCE_NOT_FOUND"
DRAFT = "draft"


def pick(instances: List[Dict[str, str]], wanted: Optional[str]) -> Tuple[Optional[str], Optional[Problem]]:
    """(instance id, None), or (None, why not). (None, None) when the project has no instance: Studio then
    decides, as for a deploy that names none."""
    if wanted:
        return _named(instances, wanted)
    if len(instances) == 1:
        return instances[0]["id"], None
    if not instances:
        return None, None
    return None, error(INSTANCE_REQUIRED, f"This project has {len(instances)} instances: choose one with --instance "
                                          f"NAME ({describe(instances)})")


def instance_params(root: Path, wanted: Optional[str]) -> Dict[str, str]:
    """Studio's `instance_id` query parameter for a read of one instance, from .kirak/project.json: the one
    `wanted` names, or the project's only one; {} when the file lists none (Studio reads the project's first).
    CommandError (INSTANCE_REQUIRED, INSTANCE_NOT_FOUND) otherwise."""
    from kirak.cli.deploy.state import instances_in_file

    instance_id, problem = pick(instances_in_file(root), wanted)
    if problem is not None:
        raise CommandError(problem.code, problem.message)
    return {"instance_id": instance_id} if instance_id else {}


def _named(instances: List[Dict[str, str]], wanted: str) -> Tuple[Optional[str], Optional[Problem]]:
    if any(row["id"] == wanted for row in instances):
        return wanted, None
    # Names are the user's words in Studio (`Staging`); an exact one wins where two differ only in case
    named = ([row for row in instances if row["name"] == wanted]
             or [row for row in instances if row["name"].casefold() == wanted.casefold()])
    if len(named) == 1:
        return named[0]["id"], None
    if named:
        ids = ", ".join(row["id"] for row in named)
        return None, error(INSTANCE_REQUIRED, f"{len(named)} instances are named '{wanted}': name one by its id "
                                              f"with --instance ({ids})")
    return None, not_found(instances, wanted, "Add an instance in Kirak Studio, then run the command again.")


def not_found(instances: List[Dict[str, str]], wanted: str, what_to_do: str) -> Problem:
    known = f"Its instances: {describe(instances)}. " if instances else "It has no instance yet. "
    return error(INSTANCE_NOT_FOUND, f"This project has no instance '{wanted}'. {known}{what_to_do}")


def describe(instances: List[Dict[str, str]]) -> str:
    """'production (essential), staging (elastic, draft)': for messages."""
    return ", ".join(_one(row) for row in instances)


def _one(row: Dict[str, str]) -> str:
    kind = row.get("target") or "?"
    if row.get("status") == DRAFT:
        kind += ", draft"
    return f"{row.get('name') or row['id']} ({kind})"

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from dotenv import dotenv_values


KEPT = "Secrets already set in Studio, kept as they are there (change them in Studio)"
REFUSED = "Secrets Studio did not save"


def describe_refused(refused: List[dict]) -> str:
    """The refused names with Studio's reason, e.g. "BIG_KEY (over its 64 KB limit), EMPTY_KEY (empty)"."""
    return ", ".join(f"{item['name']} ({_refusal_reason(item)})" for item in refused)


def _refusal_reason(item: dict) -> str:
    reason = item.get("reason")
    if reason == "too_large" and item.get("limit_bytes"):
        return f"over its {item['limit_bytes'] // 1024} KB limit"
    if reason == "too_large":
        return "too large"
    return str(reason)


@dataclass
class EnvPushResult:
    pushed: List[str] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)
    dry_run: bool = False


def _declared_secret_names(root: Path) -> Set[str]:
    from kirak.catalog.env import declared_secret_names, project_secret_names
    return declared_secret_names() | project_secret_names(root)


def collect_push_variables(
    root: Path,
    env_file: Optional[Path] = None,
) -> Tuple[Dict[str, str], List[str]]:
    """Read .env (or env_file), return (to_push, skipped) filtered to declared provider secrets."""
    path = env_file if env_file is not None else (root / ".env")
    if not path.is_file():
        return {}, []

    raw = dotenv_values(str(path))
    allowed = _declared_secret_names(root)

    to_push: Dict[str, str] = {}
    skipped: List[str] = []

    for name, value in raw.items():
        if name in allowed and value:
            to_push[name] = value
        else:
            skipped.append(name)

    return to_push, skipped


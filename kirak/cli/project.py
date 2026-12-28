# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Finding the Kirak project a CLI command runs in.

Every Kirak project has a kirak.json at its root, so the root is the nearest directory,
walking up from the starting point, that contains one. Commands therefore work from any
subdirectory of a project.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import List, Mapping, Optional

from dotenv import dotenv_values

from kirak.core.manifest import DEFAULT_MANIFEST_FILENAME
from kirak.core.problems import UsageError

ENV_FILENAME = ".env"


NOT_A_PROJECT = "not_a_project"
BAD_ARGUMENT = "bad_argument"


class NotAProjectError(UsageError):
    """Raised when no kirak.json is found from the starting directory upwards."""

    def __init__(self, start: Path) -> None:
        super().__init__(
            NOT_A_PROJECT,
            f"No Kirak project found in {start} or its parents (no {DEFAULT_MANIFEST_FILENAME}).",
            hint="Create one with `kirak new NAME` (`kirak new --here` for this directory), or pass --dir.",
        )


def find_project_root(start: Optional[Path] = None) -> Optional[Path]:
    """The nearest directory at or above `start` (default: cwd) that contains kirak.json."""
    current = (start or Path.cwd()).resolve()
    for directory in (current, *current.parents):
        if (directory / DEFAULT_MANIFEST_FILENAME).is_file():
            return directory
    return None


def require_project_root(directory: Optional[str] = None) -> Path:
    """The project root for `directory` (default: cwd), or NotAProjectError."""
    start = Path(directory) if directory else Path.cwd()
    root = find_project_root(start)
    if root is None:
        raise NotAProjectError(start.resolve())
    return root


def developer_env(root: Optional[Path]) -> Mapping[str, str]:
    """The environment the project runs with on this machine: the process environment
    with the project's .env on top (as the app loads it). Values stay in the CLI; library
    functions only ever receive names."""
    env = dict(os.environ)
    if root is not None and (root / ENV_FILENAME).is_file():
        env.update({k: v for k, v in dotenv_values(root / ENV_FILENAME).items() if v is not None})
    return env


def set_env_names(root: Optional[Path]) -> List[str]:
    """Names with a value in developer_env(). An empty value is not set: the app reads it as ""
    (a copied .env.example, or a later `NAME=` line overriding an earlier value)."""
    return [name for name, value in developer_env(root).items() if value]


def developer_redactor(start: Optional[Path] = None):
    """The Redactor for CLI output: every secret value in the developer's environment
    (process environment + the project's .env), found by declared and secret-looking names."""
    from kirak.catalog.env import declared_secret_names
    from kirak.core.redact import Redactor

    return Redactor.from_env(developer_env(find_project_root(start)), declared_secret_names())


def read_env_names_file(path: str) -> List[str]:
    """Variable names, one per line (blank lines and # comments ignored). A NAME=value line
    counts as NAME, and a NAME= line with an empty value as not set; the value is never kept."""
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise UsageError(BAD_ARGUMENT, f"Cannot read --env-names-file {path}: {exc.strerror}") from exc
    names = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, value = line.partition("=")
        if sep and not value.strip():
            continue
        names.append(name.strip())
    return names

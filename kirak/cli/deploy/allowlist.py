# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from __future__ import annotations

import os
from pathlib import Path
from typing import List

from kirak.validation.code import is_virtual_env

# Secrets and local settings: never leave the machine
_EXCLUDED_NAMES = frozenset({
    ".env",
    "kirak.local.json",
})

# The CLI's deploy credentials (kirak.cli.deploy.state); every other .kirak/ file is sent
_DEPLOY_STATE = ".kirak/deploy.json"

# Left behind when a .kirak/ write is interrupted; it holds the same claim token and code
_TEMP_SUFFIX = ".tmp"

# Local environments, caches, history and run output: not part of the project's code
_EXCLUDED_DIRS = frozenset({
    ".venv",
    "venv",
    "__pycache__",
    ".git",
    "node_modules",
    "logs",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
})

# A local `pip install -e .` makes <name>.egg-info/
_PACKAGING_SUFFIX = ".egg-info"

# Code, config, templates and text the app may read at run time; anything else (compiled
# Python, images, archives, databases) stays out of the bundle
_SENT_SUFFIXES = frozenset({
    ".py", ".json", ".txt", ".md",
    ".toml", ".yaml", ".yml", ".ini", ".cfg", ".sql",
    ".html", ".htm", ".jinja", ".jinja2", ".j2", ".css", ".js",
    ".csv", ".xml",
})

# Project files without one of those suffixes
_SENT_NAMES = frozenset({
    ".gitignore", ".gitattributes", ".dockerignore", ".editorconfig", ".python-version",
    "Dockerfile", "Procfile", "Makefile", "LICENSE",
})


def is_allowed(path: Path, root: Path) -> bool:
    try:
        rel = path.relative_to(root)
    except ValueError:
        return False
    return _is_sent_path(rel) and _is_inside(path, root.resolve())


def bundled_files(root: Path) -> List[Path]:
    """The project's files a deploy sends. Excluded folders and virtual environments of any name are never
    entered: an environment has thousands of files."""
    real_root = root.resolve()
    files = []
    for folder, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if not _is_excluded_dir(name)
                       and not is_virtual_env(Path(folder, name))]
        for name in filenames:
            path = Path(folder, name)
            # The names first: resolving a path is the slow part. os.walk lists broken links and pipes as files too
            if _is_sent_path(path.relative_to(root)) and path.is_file() and _is_inside(path, real_root):
                files.append(path)
    return files


def _is_excluded_dir(name: str) -> bool:
    return name in _EXCLUDED_DIRS or name.endswith(_PACKAGING_SUFFIX)


def _is_inside(path: Path, real_root: Path) -> bool:
    # A link to a file outside the project would send that file, not the project's own
    return path.resolve().is_relative_to(real_root)


def _is_sent_path(rel: Path) -> bool:
    """Whether the path, relative to the project, is one a deploy sends. Reads nothing from disk."""
    parts = rel.parts
    if not parts:
        return False
    if any(_is_excluded_dir(part) for part in parts[:-1]):
        return False

    name = parts[-1]
    if name in _EXCLUDED_NAMES or name.startswith(".env"):
        return False

    # Schemas, spec.json and the files Kirak Studio keeps there (admin.json)
    if parts[0] == ".kirak":
        return rel.as_posix() != _DEPLOY_STATE and rel.suffix != _TEMP_SUFFIX

    return rel.suffix in _SENT_SUFFIXES or name in _SENT_NAMES


def classify_ignored_files(root: Path) -> List[Path]:
    ignored = []
    for path in root.rglob("*"):
        if path.is_file() and not is_allowed(path, root):
            ignored.append(path)
    return ignored

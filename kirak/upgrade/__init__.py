# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Moving a project's files to the installed Kirak version (`kirak upgrade`).

kirak.json's "kirak_version" names the Kirak version the project's files are written for.
A release that changes what a project must contain ships upgrade steps (kirak/upgrade/steps.py).
A step edits the project's JSON files in memory (kirak.json, kirak.local.json, models, agents,
MCP server files) and reports what it cannot change, such as Python hooks, for a person to do.
Steps run in version order for every release after the project's kirak_version up to the
installed one, so a project can skip releases:

    kirak.json kirak_version 1.0.0, Kirak 1.2.0 installed
      -> the steps of 1.1.0, then those of 1.2.0, on the files in memory
      -> the edited files as diffs, plus the work left for a person
      -> --apply writes the files and sets kirak_version to 1.2.0

Nothing here touches the database or imports the project's code.
"""
from __future__ import annotations

import copy
import difflib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from kirak.__version__ import __version__
from kirak.catalog.project import model_files, models_location
from kirak.core.formatting import format_json
from kirak.core.problems import Problem, error, has_errors, warning

# Annotated: the problem-code scan reads `NAME = "snake_case"` lines in this file as codes.
KIRAK_VERSION_KEY: str = "kirak_version"
MANIFEST_FILE = "kirak.json"
LOCAL_FILE = "kirak.local.json"
AGENTS_DIR = "agents"
MCP_DIR = "mcp"

STATUS_CURRENT = "current"
STATUS_BEHIND = "behind"
STATUS_AHEAD = "ahead"
STATUS_UNKNOWN = "unknown"

KIRAK_VERSION_MISSING = "kirak_version_missing"
KIRAK_VERSION_INVALID = "kirak_version_invalid"
KIRAK_VERSION_AHEAD = "kirak_version_ahead"
UPGRADE_NEEDS_HUMAN = "upgrade_needs_human"
UPGRADE_FILE_UNREADABLE = "upgrade_file_unreadable"

Version = Tuple[int, int, int]

_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
# A project with no kirak_version is checked against every step up to the installed version.
_BEFORE_ANY_RELEASE: Version = (0, 0, 0)


def parse_version(text: Any) -> Optional[Version]:
    """(major, minor, patch) of an "X.Y.Z" string; None for anything else."""
    match = _VERSION_RE.match(text) if isinstance(text, str) else None
    if match is None:
        return None
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


def needs_human(message: str, file: str = "", path: str = "") -> Problem:
    """What a step reports for a change it cannot make itself."""
    return warning(UPGRADE_NEEDS_HUMAN, message, file, path)


@dataclass(frozen=True)
class UpgradeStep:
    """One change a Kirak release needs in projects written for an earlier version.

    `run` edits `ProjectFiles` in place and returns the work left for a person (needs_human).
    It must leave a project that already has the change as it is.
    """
    version: str
    id: str
    summary: str
    run: Callable[["ProjectFiles"], List[Problem]]


class ProjectFiles:
    """The project's JSON files as data for upgrade steps to edit, and its Python files to read."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.problems: List[Problem] = []
        self.documents: Dict[str, Any] = {}
        self._original_text: Dict[str, str] = {}
        self._original_data: Dict[str, Any] = {}
        for relative in self._json_files():
            self._load(relative)

    def _relative(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def _json_files(self) -> List[str]:
        paths = [self.root / MANIFEST_FILE, self.root / LOCAL_FILE]
        location = models_location(self.root)
        if location is not None and location.is_dir():
            paths.extend(model_files(location))
        elif location is not None:
            paths.append(location)
        for directory in (AGENTS_DIR, MCP_DIR):
            if (self.root / directory).is_dir():
                paths.extend(sorted((self.root / directory).glob("*.json")))
        return [self._relative(path) for path in paths if path.is_file()]

    def _load(self, relative: str) -> None:
        text = (self.root / relative).read_text(encoding="utf-8-sig")
        try:
            data = json.loads(text)
        except ValueError as exc:
            self.problems.append(error(UPGRADE_FILE_UNREADABLE, f"{relative} is not valid JSON: {exc}", relative))
            return
        self.documents[relative] = data
        self._original_text[relative] = text
        self._original_data[relative] = copy.deepcopy(data)

    def manifest(self) -> Optional[Dict[str, Any]]:
        """kirak.json as data; None when it is missing, unreadable or not an object."""
        data = self.documents.get(MANIFEST_FILE)
        return data if isinstance(data, dict) else None

    def local_manifest(self) -> Optional[Dict[str, Any]]:
        data = self.documents.get(LOCAL_FILE)
        return data if isinstance(data, dict) else None

    def models(self) -> List[Tuple[str, str, Dict[str, Any]]]:
        """(file, model name, model config) per model, wherever the project keeps them."""
        location = models_location(self.root)
        if location is None:
            return []
        if not location.is_dir():
            relative = self._relative(location)
            data = self.documents.get(relative)
            if not isinstance(data, dict):
                return []
            return [(relative, name, config) for name, config in data.items() if isinstance(config, dict)]
        found = []
        for path in model_files(location):
            relative = self._relative(path)
            config = self.documents.get(relative)
            if isinstance(config, dict):
                found.append((relative, path.stem, config))
        return found

    def agents(self) -> List[Tuple[str, Any]]:
        return self._in_directory(AGENTS_DIR)

    def mcp_servers(self) -> List[Tuple[str, Any]]:
        return self._in_directory(MCP_DIR)

    def _in_directory(self, directory: str) -> List[Tuple[str, Any]]:
        prefix = f"{directory}/"
        return [(relative, data) for relative, data in sorted(self.documents.items()) if relative.startswith(prefix)]

    def python_files(self) -> List[Tuple[str, str]]:
        """(file, source) per Python file of the project, as `kirak validate --code` finds them.
        Steps read these to report what needs a person; they never rewrite them."""
        from kirak.validation.code import _python_files

        return [(self._relative(path), path.read_text(encoding="utf-8-sig")) for path in _python_files(self.root)]

    def changed(self) -> List[str]:
        return [relative for relative in sorted(self.documents)
                if self.documents[relative] != self._original_data[relative]]

    def new_text(self, relative: str) -> str:
        return format_json(json.dumps(self.documents[relative]))

    def diff(self, relative: str) -> str:
        return "".join(difflib.unified_diff(
            self._original_text[relative].splitlines(keepends=True),
            self.new_text(relative).splitlines(keepends=True),
            fromfile=f"a/{relative}",
            tofile=f"b/{relative}",
        ))

    def write(self) -> List[str]:
        """Write every changed file; the files written."""
        written = self.changed()
        for relative in written:
            (self.root / relative).write_text(self.new_text(relative), encoding="utf-8")
        return written


@dataclass
class UpgradePlan:
    project_version: Optional[str]
    installed_version: str
    status: str
    steps: List[UpgradeStep]
    files: ProjectFiles
    problems: List[Problem] = field(default_factory=list)

    def changes(self) -> List[Dict[str, str]]:
        return [{"file": relative, "diff": self.files.diff(relative)} for relative in self.files.changed()]

    def facts(self) -> Dict[str, Any]:
        return {
            "project_kirak_version": self.project_version,
            "installed_kirak_version": self.installed_version,
            "status": self.status,
            "steps": [{"id": s.id, "version": s.version, "summary": s.summary} for s in self.steps],
            "changes": self.changes(),
        }


def _status(project: Optional[Version], installed: Version) -> str:
    if project is None:
        return STATUS_UNKNOWN
    if project == installed:
        return STATUS_CURRENT
    return STATUS_BEHIND if project < installed else STATUS_AHEAD


def _pending(steps: Iterable[UpgradeStep], after: Version, up_to: Version) -> List[UpgradeStep]:
    """The steps of every release after `after` up to `up_to`, oldest first (registry order within one)."""
    pending = [step for step in steps if after < _step_version(step) <= up_to]
    return sorted(pending, key=_step_version)


def _step_version(step: UpgradeStep) -> Version:
    version = parse_version(step.version)
    if version is None:
        raise ValueError(f"upgrade step {step.id}: version {step.version!r} is not X.Y.Z")
    return version


def plan_upgrade(root: Path, installed: str = __version__,
                 steps: Optional[Iterable[UpgradeStep]] = None) -> UpgradePlan:
    """What upgrading the project at `root` to the `installed` Kirak changes, applied to the
    files in memory only: nothing is written."""
    from kirak.upgrade.steps import STEPS

    installed_version = parse_version(installed)
    if installed_version is None:
        raise ValueError(f"installed Kirak version {installed!r} is not X.Y.Z")
    files = ProjectFiles(root)
    plan = UpgradePlan(None, installed, STATUS_UNKNOWN, [], files, list(files.problems))
    manifest = files.manifest()
    if manifest is None:
        if not has_errors(plan.problems):
            plan.problems.append(error(UPGRADE_FILE_UNREADABLE, f"{MANIFEST_FILE} is not a JSON object", MANIFEST_FILE))
        return plan

    raw = manifest.get(KIRAK_VERSION_KEY)
    project_version = parse_version(raw)
    if raw is None:
        plan.problems.append(warning(
            KIRAK_VERSION_MISSING,
            f"{MANIFEST_FILE} has no {KIRAK_VERSION_KEY}: every upgrade step up to {installed} is checked; "
            f"kirak upgrade --apply sets it to {installed}.",
            MANIFEST_FILE, KIRAK_VERSION_KEY,
        ))
    elif project_version is None:
        plan.problems.append(error(
            KIRAK_VERSION_INVALID, f"{KIRAK_VERSION_KEY} must be a version like \"1.0.0\" (got {raw!r})",
            MANIFEST_FILE, KIRAK_VERSION_KEY,
        ))
        return plan
    else:
        plan.project_version = raw

    plan.status = _status(project_version, installed_version)
    if plan.status == STATUS_AHEAD:
        plan.problems.append(error(
            KIRAK_VERSION_AHEAD,
            f"{MANIFEST_FILE} is written for Kirak {raw} but Kirak {installed} is installed: "
            f"install Kirak {raw} or newer.",
            MANIFEST_FILE, KIRAK_VERSION_KEY,
        ))
        return plan

    plan.steps = _pending(STEPS if steps is None else steps, project_version or _BEFORE_ANY_RELEASE, installed_version)
    for step in plan.steps:
        plan.problems.extend(step.run(files))
    if plan.status != STATUS_CURRENT:
        manifest[KIRAK_VERSION_KEY] = installed
    return plan

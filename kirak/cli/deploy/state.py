# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Dict, List, Optional

from kirak.core.problems import CommandError

_DEPLOY_RELATIVE = ".kirak/deploy.json"
_PROJECT_RELATIVE = ".kirak/project.json"

# deploy.json keys (gitignored, one machine). An unclaimed preview has no project.json: its project id is kept here
PREVIEW_PROJECT_ID = "preview_project_id"
PARENT_VERSION = "parent_version"
# The job of a deploy this machine did not see through (--no-wait, Ctrl+C, a lost poll): the version it saves is the
# next deploy's parent, which the next deploy asks Studio for
PENDING_JOB = "pending_job"
# The hash of an upload that waits as a draft. The user finishes it in Studio, where this machine sees no job and no
# version, so the next deploy names it as what it is built on
DRAFT_BUNDLE = "draft_bundle"
CLAIM_KEYS = ("claim_token", "claim_code", "claim_url")

PROJECT_JSON_INVALID = "PROJECT_JSON_INVALID"


def load_deploy_state(root: Path) -> Optional[dict]:
    path = root / _DEPLOY_RELATIVE
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {path}: {exc}") from exc


def save_deploy_state(root: Path, state: dict) -> None:
    target = root / _DEPLOY_RELATIVE
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(state, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(dir=target.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        if os.name == "posix":
            os.chmod(tmp, 0o600)
        os.replace(tmp, target)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_project_state(root: Path) -> Optional[dict]:
    """Read .kirak/project.json (committed). Returns None if absent."""
    path = root / _PROJECT_RELATIVE
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {path}: {exc}") from exc


def project_id_of(root: Path) -> Optional[str]:
    """The Studio project this folder deploys: project.json's, else an unclaimed preview's (deploy.json).
    CommandError for a project.json that is not Studio's: read as "no project", it would make a second one."""
    project_state = load_project_state(root)
    if project_state is not None:
        project_id = project_state.get("project_id") if isinstance(project_state, dict) else None
        if not isinstance(project_id, str) or not project_id:
            raise CommandError(PROJECT_JSON_INVALID, (
                ".kirak/project.json has no project_id: it is not the file Kirak Studio writes. Get Studio's copy "
                "from the repo it pushes to (git pull), or remove the file to deploy this folder as a new project."))
        return project_id
    preview = (load_deploy_state(root) or {}).get(PREVIEW_PROJECT_ID)
    return preview if isinstance(preview, str) and preview else None


def instances_in_file(root: Path) -> List[Dict[str, str]]:
    """The instances project.json lists, as [{id, name, target}] (the shape of Studio's instance list)."""
    listed = (load_project_state(root) or {}).get("instances")
    if not isinstance(listed, dict):
        return []
    return [{"id": str(instance_id), "name": str((entry or {}).get("name") or ""),
             "target": str((entry or {}).get("type") or "")}
            for instance_id, entry in listed.items() if isinstance(entry, dict)]


def write_project_json(root: Path, text: str, project_id: str) -> Optional[str]:
    """Write Studio's .kirak/project.json text byte for byte: Studio is its only serializer, and its copy in the
    repo must match this one. The text comes from the network into a committed file, so it is checked first: None
    once written, else why it was not (the old file is kept)."""
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        return f"Studio's .kirak/project.json is not JSON ({exc})"
    if not isinstance(parsed, dict) or str(parsed.get("project_id")) != str(project_id) \
            or not isinstance(parsed.get("instances"), dict):
        return f"Studio's .kirak/project.json is not the file of project {project_id}"
    target = root / _PROJECT_RELATIVE
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(text.encode("utf-8"))
        os.replace(tmp, target)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return None


def ensure_gitignored(root: Path) -> bool:
    """List .kirak/deploy.json in .gitignore; whether the file was changed."""
    gitignore = root / ".gitignore"
    if gitignore.exists():
        content = gitignore.read_text(encoding="utf-8")
        for line in content.splitlines():
            stripped = line.strip()
            if stripped in (".kirak/deploy.json", ".kirak/"):
                return False
        separator = "" if content.endswith("\n") else "\n"
        gitignore.write_text(
            content + separator + "\n# Kirak deployment state and credentials\n.kirak/deploy.json\n",
            encoding="utf-8",
        )
    else:
        gitignore.write_text(
            "# Kirak deployment state and credentials\n.kirak/deploy.json\n",
            encoding="utf-8",
        )
    return True


def warn_if_tracked(root: Path) -> Optional[str]:
    try:
        result = subprocess.run(
            ["git", "ls-files", "--error-unmatch", ".kirak/deploy.json"],
            capture_output=True,
            cwd=root,
            timeout=5,
        )
        if result.returncode == 0:
            return ".kirak/deploy.json is tracked in git. Run: git rm --cached .kirak/deploy.json"
    except Exception:
        pass
    return None

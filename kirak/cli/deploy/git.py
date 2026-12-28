# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Dict, Optional


def _run_git(args: list, root: Path) -> Optional[str]:
    result = subprocess.run(
        args,
        capture_output=True,
        text=True,
        cwd=root,
        timeout=10,
    )
    if result.returncode == 0:
        return result.stdout.strip()
    return None


def _is_pushed(root: Path, remote: str) -> bool:
    """HEAD is on a branch of `remote` that this clone knows of.

    Remote-tracking branches move on push and fetch, so a push made elsewhere and not fetched here
    counts as not pushed: a wrong "no" is safe, a wrong "yes" is not.
    """
    return bool(_run_git(["git", "branch", "-r", "--contains", "HEAD", "--list", f"{remote}/*"], root))


def get_git_metadata(root: Path) -> Optional[Dict[str, Any]]:
    try:
        check = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            cwd=root,
            timeout=10,
        )
        if check.returncode != 0 or check.stdout.strip() != "true":
            return None

        commit_sha = _run_git(["git", "rev-parse", "HEAD"], root) or ""
        branch = _run_git(["git", "rev-parse", "--abbrev-ref", "HEAD"], root) or ""

        remote_name = "origin"
        remote_url = _run_git(["git", "remote", "get-url", "origin"], root)
        if remote_url is None:
            remotes_out = _run_git(["git", "remote"], root)
            if remotes_out:
                first = remotes_out.splitlines()[0].strip()
                if first:
                    remote_name = first
                    remote_url = _run_git(["git", "remote", "get-url", first], root)
        remote_url = remote_url or ""

        status = subprocess.run(
            ["git", "status", "--porcelain"],
            capture_output=True,
            text=True,
            cwd=root,
            timeout=10,
        )
        uncommitted = bool(status.stdout.strip()) if status.returncode == 0 else False

        return {
            "remote_url": remote_url,
            "branch": branch,
            "commit_sha": commit_sha,
            "uncommitted_changes": uncommitted,
            "pushed": bool(remote_url and commit_sha) and _is_pushed(root, remote_name),
        }
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    except Exception:
        return None

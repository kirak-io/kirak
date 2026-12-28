# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")

NO_REPO_STUDIO_MESSAGE = (
    "Studio has changes your local code does not include.\n"
    "Link a repo in Studio to receive Studio changes locally.\n"
    "Or redeploy with --discard-studio-changes to overwrite Studio edits."
)

DETACHED_HEAD = "HEAD"  # what `git rev-parse --abbrev-ref HEAD` prints off a branch

DEPLOY_AHEAD_UNKNOWN_MESSAGE = (
    "A newer version is live, and Studio does not know its git commit, so it cannot tell whether your code includes it. "
    "Run `kirak deploy` again where that version was deployed, with everything committed. Then pull and redeploy here."
)


def pull_command(branch: Optional[str]) -> str:
    """The pull that gets a newer deploy of the current branch; plain `git pull` off a branch or outside git."""
    if not branch or branch == DETACHED_HEAD:
        return "git pull"
    return f"git pull origin {branch}"


def deploy_ahead_message(branch: Optional[str]) -> str:
    return (f"Another developer deployed a newer version. Run '{pull_command(branch)}' to get their changes, "
            "then redeploy.")


@dataclass
class ConflictResult:
    can_retry: bool
    ancestor_proof: Optional[str]
    message: str
    pr_url: Optional[str]


def resolve_deploy_ahead(root: Path, commit_sha: str, branch: Optional[str] = None) -> ConflictResult:
    """`commit_sha`: the commit the newer version was deployed from, "" when Studio does not know it. Code that
    includes it may replace that version, also in a fresh clone, which has no .kirak/deploy.json. `branch`: the
    current one, which the pull names."""
    if _SHA_RE.match(commit_sha) and _is_ancestor(commit_sha, root):
        return ConflictResult(
            can_retry=True,
            ancestor_proof=commit_sha,
            message="Local code includes the newer deploy. Retrying with ancestor proof.",
            pr_url=None,
        )
    return ConflictResult(
        can_retry=False,
        ancestor_proof=None,
        message=deploy_ahead_message(branch) if commit_sha else DEPLOY_AHEAD_UNKNOWN_MESSAGE,
        pr_url=None,
    )


def _commit_exists(sha: str, root: Path) -> bool:
    try:
        result = subprocess.run(
            ["git", "cat-file", "-e", f"{sha}^{{commit}}"],
            capture_output=True,
            cwd=root,
            timeout=10,
        )
        return result.returncode == 0
    except Exception:
        return False


def _fetch_origin(root: Path) -> bool:
    """Studio pushes to the branch the user selected, so the commit can be on any branch of origin."""
    try:
        result = subprocess.run(
            ["git", "fetch", "origin"],
            capture_output=True,
            cwd=root,
            timeout=30,
        )
        return result.returncode == 0
    except Exception:
        return False


def _is_ancestor(sha: str, root: Path) -> bool:
    try:
        result = subprocess.run(
            ["git", "merge-base", "--is-ancestor", sha, "HEAD"],
            capture_output=True,
            cwd=root,
            timeout=10,
        )
        return result.returncode == 0
    except Exception:
        return False


def resolve_studio_ahead(
    root: Path,
    commit_sha: str,
    pr_url: Optional[str] = None,
) -> ConflictResult:
    if not commit_sha:
        return ConflictResult(
            can_retry=False,
            ancestor_proof=None,
            message=NO_REPO_STUDIO_MESSAGE,
            pr_url=None,
        )

    if not _SHA_RE.match(commit_sha):
        return ConflictResult(
            can_retry=False,
            ancestor_proof=None,
            message=f"Studio returned an invalid commit SHA: {commit_sha!r}. Contact support.",
            pr_url=pr_url,
        )

    if not _commit_exists(commit_sha, root):
        _fetch_origin(root)

    if _is_ancestor(commit_sha, root):
        return ConflictResult(
            can_retry=True,
            ancestor_proof=commit_sha,
            message="Local code subsumes Studio changes. Retrying with ancestor proof.",
            pr_url=pr_url,
        )

    lines = ["Studio has changes your local code does not include."]
    if pr_url:
        lines.append(f"Merge the Studio PR to continue: {pr_url}")
    else:
        lines.append(f"Studio pushed commit {commit_sha[:7]} to your repository. Run 'git pull' (or fetch and merge "
                     "the branch it went to) so your code has it, then redeploy.")
    lines.append("Or redeploy with --discard-studio-changes to overwrite Studio edits.")

    return ConflictResult(
        can_retry=False,
        ancestor_proof=None,
        message="\n".join(lines),
        pr_url=pr_url,
    )

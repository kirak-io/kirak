# SPDX-License-Identifier: Apache-2.0
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest

from kirak.cli.deploy.conflict import (
    DEPLOY_AHEAD_UNKNOWN_MESSAGE,
    ConflictResult,
    deploy_ahead_message,
    pull_command,
    resolve_deploy_ahead,
    resolve_studio_ahead,
)

VALID_SHA = "a1b2c3d4e5f67890123456789abcdef012345678"
PR_URL = "https://github.com/acme/shop/pull/42"


def _commit(root: Path, name: str) -> str:
    (root / name).write_text(name)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t.t"]
    subprocess.run([*git, "add", "."], cwd=root, check=True, capture_output=True)
    subprocess.run([*git, "commit", "-m", name], cwd=root, check=True, capture_output=True)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


def test_code_that_includes_the_newer_deploy_retries_with_its_commit(tmp_path):
    """A fresh clone has no deploy.json, so only git can say that it has the live version."""
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    deployed = _commit(tmp_path, "deployed")
    _commit(tmp_path, "newer")
    result = resolve_deploy_ahead(tmp_path, deployed)
    assert (result.can_retry, result.ancestor_proof) == (True, deployed)


def test_code_without_the_newer_deploy_is_told_to_pull(tmp_path):
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    _commit(tmp_path, "mine")
    result = resolve_deploy_ahead(tmp_path, VALID_SHA, "develop")
    assert (result.can_retry, result.ancestor_proof, result.message) == (False, None, deploy_ahead_message("develop"))


@pytest.mark.parametrize("sha, message", [("", DEPLOY_AHEAD_UNKNOWN_MESSAGE),
                                          ("--not-a-sha", deploy_ahead_message("main"))])
def test_a_newer_deploy_without_a_usable_commit_is_refused(tmp_path, sha, message):
    result = resolve_deploy_ahead(tmp_path, sha, "main")
    assert (result.can_retry, result.message) == (False, message)


@pytest.mark.parametrize("branch, command", [("develop", "git pull origin develop"), ("feature/x", "git pull origin feature/x"),
                                             ("HEAD", "git pull"), ("", "git pull"), (None, "git pull")])
def test_the_pull_names_the_current_branch(branch, command):
    """It said 'git pull origin main' on every branch; a detached HEAD or no git has no branch to name."""
    assert pull_command(branch) == command
    assert f"'{command}'" in deploy_ahead_message(branch)


def test_resolve_studio_ahead_invalid_sha(tmp_path):
    result = resolve_studio_ahead(tmp_path, "not-a-sha", PR_URL)
    assert result.can_retry is False
    assert "invalid" in result.message.lower()


def test_resolve_studio_ahead_without_repo_offers_link_or_discard(tmp_path):
    """A project with no linked repo has no commit or PR: say how to get the changes, not that the SHA is bad."""
    result = resolve_studio_ahead(tmp_path, "", None)
    assert result.can_retry is False
    assert result.ancestor_proof is None
    assert "invalid" not in result.message.lower()
    assert "Link a repo in Studio" in result.message
    assert "--discard-studio-changes" in result.message


def test_resolve_studio_ahead_short_sha(tmp_path):
    result = resolve_studio_ahead(tmp_path, "abc123", PR_URL)
    assert result.can_retry is False


def test_resolve_studio_ahead_ancestor_proof_returned(tmp_path):
    with patch("subprocess.run") as mock_run:
        mock_run.side_effect = [
            MagicMock(returncode=0),  # cat-file (commit exists)
            MagicMock(returncode=0),  # merge-base --is-ancestor (is ancestor)
        ]
        result = resolve_studio_ahead(tmp_path, VALID_SHA, PR_URL)
    assert result.can_retry is True
    assert result.ancestor_proof == VALID_SHA


def test_resolve_studio_ahead_fetches_when_commit_unknown(tmp_path):
    with patch("subprocess.run") as mock_run:
        mock_run.side_effect = [
            MagicMock(returncode=1),  # cat-file (commit NOT found)
            MagicMock(returncode=0),  # git fetch
            MagicMock(returncode=0),  # merge-base --is-ancestor (is ancestor after fetch)
        ]
        result = resolve_studio_ahead(tmp_path, VALID_SHA, PR_URL)
    assert result.can_retry is True
    calls = mock_run.call_args_list
    assert any("fetch" in str(c) for c in calls)


def test_resolve_studio_ahead_rejection_with_pr_url(tmp_path):
    with patch("subprocess.run") as mock_run:
        mock_run.side_effect = [
            MagicMock(returncode=0),  # cat-file (exists)
            MagicMock(returncode=1),  # merge-base (NOT ancestor)
        ]
        result = resolve_studio_ahead(tmp_path, VALID_SHA, PR_URL)
    assert result.can_retry is False
    assert PR_URL in result.message
    assert result.pr_url == PR_URL


def test_resolve_studio_ahead_rejection_without_pr_url(tmp_path):
    with patch("subprocess.run") as mock_run:
        mock_run.side_effect = [
            MagicMock(returncode=0),
            MagicMock(returncode=1),
        ]
        result = resolve_studio_ahead(tmp_path, VALID_SHA, None)
    assert result.can_retry is False
    assert "studio/changes" not in result.message
    assert VALID_SHA[:7] in result.message and "git pull" in result.message
    assert "--discard-studio-changes" in result.message


def test_resolve_studio_ahead_fetches_every_branch_of_origin_for_a_commit_it_lacks(tmp_path):
    """Studio pushes to the branch the user selected, so the commit can be on any branch."""
    with patch("subprocess.run") as mock_run:
        mock_run.side_effect = [
            MagicMock(returncode=1),  # cat-file (commit NOT found)
            MagicMock(returncode=0),  # git fetch
            MagicMock(returncode=0),  # merge-base --is-ancestor
        ]
        resolve_studio_ahead(tmp_path, VALID_SHA, None)
    fetch = next(c.args[0] for c in mock_run.call_args_list if "fetch" in c.args[0])
    assert fetch == ["git", "fetch", "origin"]


def test_resolve_studio_ahead_subprocess_exception(tmp_path):
    with patch("subprocess.run", side_effect=FileNotFoundError):
        result = resolve_studio_ahead(tmp_path, VALID_SHA, PR_URL)
    assert result.can_retry is False

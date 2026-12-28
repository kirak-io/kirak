# SPDX-License-Identifier: Apache-2.0
import shutil
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from kirak.cli.deploy.git import get_git_metadata


def _make_responses(responses: list):
    index = [0]

    def _run(args, **kwargs):
        i = index[0]
        rc, out = responses[i] if i < len(responses) else (1, "")
        index[0] += 1
        mock = MagicMock()
        mock.returncode = rc
        mock.stdout = out
        mock.stderr = ""
        return mock

    return _run


def test_returns_none_when_not_git_repo(tmp_path):
    with patch("subprocess.run", _make_responses([(1, "false")])):
        assert get_git_metadata(tmp_path) is None


def test_returns_none_when_git_not_on_path(tmp_path):
    with patch("subprocess.run", side_effect=FileNotFoundError):
        assert get_git_metadata(tmp_path) is None


def test_returns_correct_commit_sha(tmp_path):
    sha = "a1b2c3d4e5f67890123456789abcdef012345678"
    responses = [
        (0, "true"),
        (0, sha),
        (0, "main"),
        (0, "https://github.com/acme/shop.git"),
        (0, ""),
    ]
    with patch("subprocess.run", _make_responses(responses)):
        result = get_git_metadata(tmp_path)
    assert result["commit_sha"] == sha


def test_returns_correct_branch(tmp_path):
    responses = [
        (0, "true"),
        (0, "a" * 40),
        (0, "feature/my-branch"),
        (0, "https://github.com/x/y.git"),
        (0, ""),
    ]
    with patch("subprocess.run", _make_responses(responses)):
        result = get_git_metadata(tmp_path)
    assert result["branch"] == "feature/my-branch"


def test_remote_url_empty_when_no_origin(tmp_path):
    responses = [
        (0, "true"),
        (0, "a" * 40),
        (0, "main"),
        (1, ""),
        (0, ""),
        (0, ""),
    ]
    with patch("subprocess.run", _make_responses(responses)):
        result = get_git_metadata(tmp_path)
    assert result["remote_url"] == ""


def test_remote_url_present(tmp_path):
    url = "https://github.com/acme/shop.git"
    responses = [
        (0, "true"),
        (0, "a" * 40),
        (0, "main"),
        (0, url),
        (0, ""),
    ]
    with patch("subprocess.run", _make_responses(responses)):
        result = get_git_metadata(tmp_path)
    assert result["remote_url"] == url


def test_uncommitted_changes_true(tmp_path):
    responses = [
        (0, "true"),
        (0, "a" * 40),
        (0, "main"),
        (0, "https://github.com/x/y.git"),
        (0, " M somefile.py\n"),
    ]
    with patch("subprocess.run", _make_responses(responses)):
        result = get_git_metadata(tmp_path)
    assert result["uncommitted_changes"] is True


def test_uncommitted_changes_false(tmp_path):
    responses = [
        (0, "true"),
        (0, "a" * 40),
        (0, "main"),
        (0, "https://github.com/x/y.git"),
        (0, ""),
    ]
    with patch("subprocess.run", _make_responses(responses)):
        result = get_git_metadata(tmp_path)
    assert result["uncommitted_changes"] is False


def test_detached_head_branch(tmp_path):
    responses = [
        (0, "true"),
        (0, "a" * 40),
        (0, "HEAD"),
        (0, "https://github.com/x/y.git"),
        (0, ""),
    ]
    with patch("subprocess.run", _make_responses(responses)):
        result = get_git_metadata(tmp_path)
    assert result["branch"] == "HEAD"


def test_returns_none_on_unexpected_exception(tmp_path):
    with patch("subprocess.run", side_effect=RuntimeError("unexpected")):
        assert get_git_metadata(tmp_path) is None


URL = "https://github.com/acme/shop.git"


def test_pushed_when_a_branch_of_the_remote_has_the_head(tmp_path):
    responses = [(0, "true"), (0, "a" * 40), (0, "main"), (0, URL), (0, ""), (0, "  origin/main")]
    with patch("subprocess.run", _make_responses(responses)):
        assert get_git_metadata(tmp_path)["pushed"] is True


def test_not_pushed_when_no_branch_of_the_remote_has_the_head(tmp_path):
    responses = [(0, "true"), (0, "a" * 40), (0, "main"), (0, URL), (0, ""), (0, "")]
    with patch("subprocess.run", _make_responses(responses)):
        assert get_git_metadata(tmp_path)["pushed"] is False


def test_not_pushed_when_there_is_no_remote(tmp_path):
    responses = [(0, "true"), (0, "a" * 40), (0, "main"), (1, ""), (0, ""), (0, ""), (0, "  origin/main")]
    with patch("subprocess.run", _make_responses(responses)):
        result = get_git_metadata(tmp_path)
    assert result["remote_url"] == "" and result["pushed"] is False


def test_pushed_looks_only_at_the_remote_whose_url_is_reported(tmp_path):
    seen = []
    responses = [(0, "true"), (0, "a" * 40), (0, "main"), (1, ""), (0, "upstream"), (0, URL), (0, ""), (0, "  upstream/main")]
    answer = _make_responses(responses)

    def run(args, **kwargs):
        seen.append(args)
        return answer(args, **kwargs)

    with patch("subprocess.run", run):
        assert get_git_metadata(tmp_path)["pushed"] is True
    assert seen[-1][-1] == "upstream/*"


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_pushed_follows_a_real_push(tmp_path):
    remote, work = tmp_path / "remote.git", tmp_path / "work"
    remote.mkdir()
    work.mkdir()

    def git(*args, cwd=work):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                       cwd=cwd, check=True, capture_output=True)

    git("init", "--bare", cwd=remote)
    git("init")
    git("symbolic-ref", "HEAD", "refs/heads/main")
    (work / "a.txt").write_text("1")
    git("add", ".")
    git("commit", "-m", "one")
    git("remote", "add", "origin", str(remote))
    assert get_git_metadata(work)["pushed"] is False

    git("push", "origin", "main")
    assert get_git_metadata(work)["pushed"] is True

    (work / "a.txt").write_text("2")
    git("commit", "-am", "two")
    meta = get_git_metadata(work)
    assert meta["pushed"] is False and meta["uncommitted_changes"] is False

    git("push", "origin", "main")
    assert get_git_metadata(work)["pushed"] is True

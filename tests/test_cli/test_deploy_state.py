# SPDX-License-Identifier: Apache-2.0
import json
import os
from unittest.mock import patch

import pytest

from kirak.cli.deploy.state import (
    PROJECT_JSON_INVALID,
    ensure_gitignored,
    instances_in_file,
    load_deploy_state,
    load_project_state,
    project_id_of,
    save_deploy_state,
    warn_if_tracked,
    write_project_json,
)
from kirak.core.problems import CommandError

# The text Studio serializes: the CLI writes it byte for byte
STUDIO_TEXT = (
    '{\n  "project_id": "0193f7a2",\n  "instances": {\n'
    '    "0193f7b0": {"name": "production", "type": "essential"},\n'
    '    "0193f7c4": {"name": "staging", "type": "elastic"}\n  }\n}\n'
)


def test_save_creates_directory_and_file(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    state = {"project_id": "proj_abc", "version": "v1"}
    save_deploy_state(root, state)
    path = root / ".kirak" / "deploy.json"
    assert path.exists()
    assert json.loads(path.read_text()) == state


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions only")
def test_save_sets_mode_0600(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    save_deploy_state(root, {"project_id": "x"})
    path = root / ".kirak" / "deploy.json"
    assert path.stat().st_mode & 0o777 == 0o600


def test_load_returns_none_for_missing(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    assert load_deploy_state(root) is None


def test_load_returns_parsed_dict(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    state = {"project_id": "proj_abc"}
    save_deploy_state(root, state)
    assert load_deploy_state(root) == state


def test_ensure_gitignored_creates_gitignore(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    ensure_gitignored(root)
    content = (root / ".gitignore").read_text()
    assert ".kirak/deploy.json" in content


def test_ensure_gitignored_appends_to_existing(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".gitignore").write_text("*.pyc\n")
    ensure_gitignored(root)
    content = (root / ".gitignore").read_text()
    assert ".kirak/deploy.json" in content
    assert "*.pyc" in content


def test_ensure_gitignored_no_duplicate(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".gitignore").write_text(".kirak/deploy.json\n")
    ensure_gitignored(root)
    assert (root / ".gitignore").read_text().count(".kirak/deploy.json") == 1


def test_ensure_gitignored_no_duplicate_when_dir_ignored(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".gitignore").write_text(".kirak/\n")
    ensure_gitignored(root)
    content = (root / ".gitignore").read_text()
    assert ".kirak/deploy.json" not in content


def test_write_project_json_keeps_studio_bytes(tmp_path):
    assert write_project_json(tmp_path, STUDIO_TEXT, "0193f7a2") is None
    assert (tmp_path / ".kirak" / "project.json").read_bytes() == STUDIO_TEXT.encode("utf-8")


def test_write_project_json_refuses_another_projects_file(tmp_path):
    assert write_project_json(tmp_path, STUDIO_TEXT, "0193f7a2") is None
    other = STUDIO_TEXT.replace("0193f7a2", "0193ffff")
    reason = write_project_json(tmp_path, other, "0193f7a2")
    assert reason is not None and "0193f7a2" in reason
    assert (tmp_path / ".kirak" / "project.json").read_text(encoding="utf-8") == STUDIO_TEXT


def test_write_project_json_refuses_text_that_is_not_json(tmp_path):
    reason = write_project_json(tmp_path, "<html>proxy error</html>", "0193f7a2")
    assert reason is not None and "not JSON" in reason
    assert not (tmp_path / ".kirak" / "project.json").exists()


def test_load_project_state_returns_none_for_missing(tmp_path):
    assert load_project_state(tmp_path) is None


def test_project_id_of_reads_studio_file(tmp_path):
    write_project_json(tmp_path, STUDIO_TEXT, "0193f7a2")
    assert project_id_of(tmp_path) == "0193f7a2"


def test_project_id_of_reads_a_previews_id_from_deploy_json(tmp_path):
    save_deploy_state(tmp_path, {"preview_project_id": "0193d1aa", "claim_token": "ct"})
    assert project_id_of(tmp_path) == "0193d1aa"


def test_project_id_of_is_none_before_a_first_deploy(tmp_path):
    assert project_id_of(tmp_path) is None


def test_project_id_of_refuses_a_file_that_is_not_studios(tmp_path):
    # Read as "no project", an old CLI-written file would make the next deploy create a second project
    (tmp_path / ".kirak").mkdir()
    (tmp_path / ".kirak" / "project.json").write_text(
        json.dumps({"deployments": {"production": {"project_id": "0193f7a2"}}}), encoding="utf-8")
    with pytest.raises(CommandError) as raised:
        project_id_of(tmp_path)
    assert raised.value.code == PROJECT_JSON_INVALID


def test_instances_in_file_lists_studio_instances(tmp_path):
    write_project_json(tmp_path, STUDIO_TEXT, "0193f7a2")
    assert instances_in_file(tmp_path) == [
        {"id": "0193f7b0", "name": "production", "target": "essential"},
        {"id": "0193f7c4", "name": "staging", "target": "elastic"},
    ]


def test_instances_in_file_is_empty_without_a_file(tmp_path):
    assert instances_in_file(tmp_path) == []


def test_warn_if_tracked_returns_none_when_not_tracked(tmp_path):
    with patch("subprocess.run") as mock_run:
        mock_run.return_value.returncode = 1
        assert warn_if_tracked(tmp_path) is None


def test_warn_if_tracked_returns_warning_when_tracked(tmp_path):
    with patch("subprocess.run") as mock_run:
        mock_run.return_value.returncode = 0
        result = warn_if_tracked(tmp_path)
    assert result is not None
    assert ".kirak/deploy.json" in result


def test_ensure_gitignored_says_whether_it_changed_the_file(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    assert ensure_gitignored(root) is True
    assert ensure_gitignored(root) is False
    (root / ".gitignore").write_text("*.pyc")
    assert ensure_gitignored(root) is True
    (root / ".gitignore").write_text(".kirak/\n")
    assert ensure_gitignored(root) is False

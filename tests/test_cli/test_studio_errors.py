# SPDX-License-Identifier: Apache-2.0
"""The commands that ask Studio report one code per condition, Studio's own code when it
answered with one, and exit 1 for a runtime failure (exit 2 is for usage errors only)."""
import json
import os
from unittest.mock import MagicMock, patch

import httpx
import pytest
from typer.testing import CliRunner

from kirak.cli import _app
from tests.test_cli.project_files import write_studio_file

runner = CliRunner()

# (CLI arguments, a 200 answer for the command's first request)
COMMANDS = {
    "logs": (["logs"], {"data": {"state": "validated", "step": "done"}}),
    "instance-type": (["instance-type"], {"data": {"instance_type": "Essential", "extra": False}}),
    "db status --deployed": (["db", "status", "--deployed"], {"data": {"applied": {}}}),
}


def _project(tmp_path, with_project_id=True):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text('{"name": "test"}')
    if with_project_id:
        write_studio_file(root, "42")
    return root


def _studio(status_code, body):
    response = MagicMock(spec=httpx.Response)
    response.status_code = status_code
    response.json.return_value = body
    client = MagicMock()
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    client.request.return_value = response
    return client


@pytest.fixture
def in_tmp(tmp_path, monkeypatch):
    """Every command runs from inside the project: `kirak db status` has no --dir."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _run(tmp_path, command, token="tok_abc", answer=None, with_project_id=True, raises=None):
    root = _project(tmp_path, with_project_id)
    os.chdir(root)
    args, ok = COMMANDS[command]
    client = _studio(*(answer or (200, ok)))
    if raises is not None:
        client.request.side_effect = raises
    with patch("kirak.cli.deploy.client.get_token", return_value=token), \
         patch("httpx.Client", return_value=client):
        result = runner.invoke(_app, [*args, "--json"])
    return result, json.loads(result.output)["problems"]


@pytest.mark.parametrize("command", list(COMMANDS))
def test_not_logged_in_is_not_logged_in_and_exit_1(in_tmp, command):
    result, problems = _run(in_tmp, command, token=None)
    assert result.exit_code == 1
    assert [p["code"] for p in problems] == ["NOT_LOGGED_IN"]


@pytest.mark.parametrize("command", list(COMMANDS))
def test_a_refused_login_is_session_expired_and_exit_1(in_tmp, command):
    result, problems = _run(in_tmp, command, answer=(401, {"error": "NOT_LOGGED_IN"}))
    assert result.exit_code == 1
    assert [p["code"] for p in problems] == ["SESSION_EXPIRED"]


@pytest.mark.parametrize("command", list(COMMANDS))
def test_studio_unreachable_is_one_code_and_exit_1(in_tmp, command):
    result, problems = _run(in_tmp, command, raises=httpx.ConnectError("refused"))
    assert result.exit_code == 1
    assert [p["code"] for p in problems] == ["STUDIO_UNREACHABLE"]


@pytest.mark.parametrize("command", list(COMMANDS))
def test_studios_code_is_passed_through_with_its_message(in_tmp, command):
    body = {"error": "NOT_DEPLOYED", "message": "This project has not been deployed yet"}
    result, problems = _run(in_tmp, command, answer=(409, body))
    assert result.exit_code == 1
    assert [p["code"] for p in problems] == ["NOT_DEPLOYED"]
    assert "not been deployed yet" in problems[0]["message"]


@pytest.mark.parametrize("command", list(COMMANDS))
def test_an_answer_without_studios_code_is_studio_error(in_tmp, command):
    result, problems = _run(in_tmp, command, answer=(502, "<html>Bad gateway</html>"))
    assert result.exit_code == 1
    assert [p["code"] for p in problems] == ["STUDIO_ERROR"]
    assert "502" in problems[0]["message"]


@pytest.mark.parametrize("command", list(COMMANDS))
def test_a_folder_never_deployed_is_no_project_and_exit_1(in_tmp, command):
    result, problems = _run(in_tmp, command, with_project_id=False)
    assert result.exit_code == 1
    assert [p["code"] for p in problems] == ["NO_PROJECT"]


def test_env_push_not_logged_in_is_not_logged_in_and_exit_1(tmp_path):
    root = _project(tmp_path)
    (root / ".env").write_text("OPENAI_API_KEY=sk-abc\n")
    with patch("kirak.cli.deploy.client.get_token", return_value=None), \
         patch("kirak.cli.deploy.env_push._declared_secret_names", return_value={"OPENAI_API_KEY"}):
        result = runner.invoke(_app, ["env", "push", "--json", "--dir", str(root)])
    assert result.exit_code == 1
    assert [p["code"] for p in json.loads(result.output)["problems"]] == ["NOT_LOGGED_IN"]

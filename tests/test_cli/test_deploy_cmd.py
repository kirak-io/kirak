# SPDX-License-Identifier: Apache-2.0
"""Tests for `kirak deploy --json`."""
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from kirak.cli import _app
from kirak.core.problems import Problem

runner = CliRunner()

_FAKE_DATA = {
    "project_id": "p1",
    "version": "3",
    "url": "https://myapp.kirak.dev",
}


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text('{"name": "test"}')
    return root


def test_deploy_json_success(tmp_path):
    root = _project(tmp_path)
    with patch(
        "kirak.cli.deploy.engine.execute_deploy",
        return_value=(_FAKE_DATA, []),
    ):
        result = runner.invoke(_app, ["deploy", "--json", "--dir", str(root)])

    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["ok"] is True
    assert data["data"]["url"] == "https://myapp.kirak.dev"
    assert data["data"]["version"] == "3"
    assert data["command"] == "deploy"


def test_the_text_result_of_a_deploy_names_what_it_deleted(tmp_path):
    root = _project(tmp_path)
    data = {**_FAKE_DATA, "accepted_data_loss": ["column posts.summary", "table drafts"]}
    with patch("kirak.cli.deploy.engine.execute_deploy", return_value=(data, [])):
        result = runner.invoke(_app, ["deploy", "--dir", str(root)])

    assert result.exit_code == 0, result.output
    assert "Data deleted   column posts.summary, table drafts" in result.output


def test_deploy_json_failure(tmp_path):
    root = _project(tmp_path)
    problem = Problem("error", "INTAKE_FAILED", "worker crash")
    with patch(
        "kirak.cli.deploy.engine.execute_deploy",
        return_value=(None, [problem]),
    ):
        result = runner.invoke(_app, ["deploy", "--json", "--dir", str(root)])

    assert result.exit_code == 1
    data = json.loads(result.stdout)
    assert data["ok"] is False
    assert any(p["code"] == "INTAKE_FAILED" for p in data["problems"])


_OPTIONS = {
    "targets": [{"target": "edge", "available": True, "cost": "free", "price": None, "reason": None},
                {"target": "essential", "available": True, "cost": "extra", "price": "7.00", "reason": None, "name": "Essential"}],
    "dedicated": {"target": "dedicated", "location": "nbg1", "sizes": [
        {"size": "cx23", "name": "Small", "cores": 2, "memory_gb": 4, "disk_gb": 40, "price": "4.50"}]},
}


def test_options_json_returns_where_the_account_can_deploy():
    with patch("kirak.cli.deploy.engine.load_options", return_value=(_OPTIONS, [])):
        result = runner.invoke(_app, ["deploy", "--options", "--json"])

    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["ok"] is True and data["command"] == "deploy" and data["data"] == _OPTIONS


def test_options_as_text_lists_each_host_with_its_cost():
    with patch("kirak.cli.deploy.engine.load_options", return_value=(_OPTIONS, [])):
        result = runner.invoke(_app, ["deploy", "--options"])

    assert result.exit_code == 0, result.output
    assert "--type edge" in result.output and "cloud_run" not in result.output and "--type essential" in result.output
    assert "$7.00/month, bought in Kirak Studio" in result.output
    assert "--size small" in result.output and "$4.50/month" in result.output
    assert "cx23" not in result.output and "nbg1" not in result.output  # No provider names


def test_options_needs_no_project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with patch("kirak.cli.deploy.engine.load_options", return_value=(_OPTIONS, [])):
        result = runner.invoke(_app, ["deploy", "--options"])

    assert result.exit_code == 0, result.output


def test_options_without_a_login_says_to_log_in():
    with patch("kirak.cli.auth.token_store.get_token", return_value=None):
        result = runner.invoke(_app, ["deploy", "--options", "--json"])

    assert result.exit_code == 1
    data = json.loads(result.output)
    assert data["ok"] is False and data["problems"][0]["code"] == "NOT_LOGGED_IN"


def test_options_without_a_login_is_a_full_error_block():
    with patch("kirak.cli.auth.token_store.get_token", return_value=None):
        result = runner.invoke(_app, ["deploy", "--options"])

    assert result.stderr == ("error  Not logged in.\n"
                             "       Log in to see where you can deploy.\n"
                             "       next: kirak login --no-wait\n"
                             "       Code: NOT_LOGGED_IN\n")


def test_type_and_size_reach_the_deploy(tmp_path):
    root = _project(tmp_path)
    with patch("kirak.cli.deploy.engine.execute_deploy", return_value=(_FAKE_DATA, [])) as deploy:
        result = runner.invoke(_app, ["deploy", "--type", "dedicated", "--size", "cx23", "--json", "--dir", str(root)])

    assert result.exit_code == 0, result.output
    assert (deploy.call_args.kwargs["instance_type"], deploy.call_args.kwargs["size"]) == ("dedicated", "cx23")


def test_host_is_gone(tmp_path):
    root = _project(tmp_path)
    with patch("kirak.cli.deploy.engine.execute_deploy", return_value=(_FAKE_DATA, [])) as deploy:
        result = runner.invoke(_app, ["deploy", "--host", "vps", "--dir", str(root)])

    assert result.exit_code == 2 and not deploy.called


def test_choose_reaches_the_deploy(tmp_path):
    root = _project(tmp_path)
    with patch("kirak.cli.deploy.engine.execute_deploy", return_value=(_FAKE_DATA, [])) as deploy:
        runner.invoke(_app, ["deploy", "--choose", "--dir", str(root)])

    assert deploy.call_args.kwargs["choose"] is True


def test_no_menu_is_offered_to_a_script(tmp_path):
    root = _project(tmp_path)
    with patch("kirak.cli.deploy.engine.execute_deploy", return_value=(_FAKE_DATA, [])) as deploy:
        runner.invoke(_app, ["deploy", "--dir", str(root)])

    assert deploy.call_args.kwargs["prompter"] is None
    assert deploy.call_args.kwargs["instance_type"] is None


@pytest.mark.parametrize("data, code", [
    ({"instances": [{"id": "a", "name": "web", "target": "elastic", "status": "running", "url": None}]},
     "INSTANCE_REQUIRED"),
    (None, "NOT_LOGGED_IN"),
])
def test_a_stop_prints_nothing_on_stdout(tmp_path, data, code):
    """The stop's block is on stderr; stdout had an empty line."""
    root = _project(tmp_path)
    with patch("kirak.cli.deploy.engine.execute_deploy", return_value=(data, [Problem("error", code, "Stopped")])):
        result = runner.invoke(_app, ["deploy", "--dir", str(root)])

    assert result.exit_code == 1 and result.stdout == ""
    assert "Stopped" in result.stderr


def test_the_cloud_and_region_reach_the_deploy(tmp_path):
    root = _project(tmp_path)
    with patch("kirak.cli.deploy.engine.execute_deploy", return_value=(_FAKE_DATA, [])) as deploy:
        result = runner.invoke(_app, ["deploy", "--type", "own-cloud", "--cloud", "aws", "--region", "eu-west-1",
                                      "--size", "t3.small", "--json", "--dir", str(root)])

    assert result.exit_code == 0, result.output
    kwargs = deploy.call_args.kwargs
    assert (kwargs["instance_type"], kwargs["cloud"], kwargs["region"], kwargs["size"]) == (
        "own-cloud", "aws", "eu-west-1", "t3.small")


def test_a_cloud_is_never_printed_with_its_credentials(tmp_path, monkeypatch):
    root = _project(tmp_path)
    monkeypatch.setenv("KIRAK_HOSTING_GCP_SERVICE_ACCOUNT_JSON", '{"private_key": "very-long-private-key-material"}')
    problem = Problem("error", "BYOC_CLOUD_REFUSED", 'rejected {"private_key": "very-long-private-key-material"}')
    with patch("kirak.cli.deploy.engine.execute_deploy", return_value=(None, [problem])):
        result = runner.invoke(_app, ["deploy", "--type", "own-cloud", "--cloud", "gcp", "--dir", str(root)])

    assert result.exit_code == 1
    assert "very-long-private-key-material" not in result.output

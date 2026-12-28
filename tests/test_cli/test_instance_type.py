# SPDX-License-Identifier: Apache-2.0
"""kirak instance-type: show a paid app's type, switch a paid extra between Essential and Elastic."""
import json
from unittest.mock import MagicMock, patch

import httpx
import pytest
from typer.testing import CliRunner

from kirak.cli import _app
from tests.test_cli.project_files import write_studio_file

runner = CliRunner()

ELASTIC = {"size": "elastic", "name": "Elastic", "past_allowance": "bill", "price": "15.00"}
ESSENTIAL_EXTRA = {"instance_type": "Essential", "extra": True, "monthly_price": "10.00", "past_allowance": "pause",
               "max_replicas": 1, "switch_to": [ELASTIC]}
INCLUDED = {"instance_type": "Essential", "extra": False, "monthly_price": None, "past_allowance": "pause",
            "max_replicas": 1, "switch_to": []}
SWITCHED = {"queued": True, "deployment_id": 3, "instance_type": "Elastic", "monthly_price": "15.00",
            "max_replicas": 10}


def _project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text('{"name": "test"}')
    write_studio_file(root, "42")
    return root


def _response(status_code, body):
    response = MagicMock(spec=httpx.Response)
    response.status_code = status_code
    response.json.return_value = body
    return response


def _studio(*answers):
    """An httpx.Client whose requests get these (status, body) answers in turn."""
    client = MagicMock()
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    client.request.side_effect = [_response(status, body) for status, body in answers]
    return client


def _run(tmp_path, args, *answers, token="tok_abc", stdin_tty=True):
    root = _project(tmp_path)
    client = _studio(*answers)
    with patch("kirak.cli.deploy.client.get_token", return_value=token), \
         patch("httpx.Client", return_value=client), \
         patch("kirak.cli.commands.instance_type._interactive", return_value=stdin_tty):
        result = runner.invoke(_app, ["instance-type", *args, "--dir", str(root)])
    return result, client


def test_without_a_type_it_shows_the_current_one_and_the_switch(tmp_path):
    result, client = _run(tmp_path, [], (200, ESSENTIAL_EXTRA))
    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        "Type:                Essential (extra, $10.00/month)",
        "Replicas:            up to 1",
        "Past the allowance:  the app is paused until the 1st",
        "",
        "Switch to  Price         Past the allowance                               Command",
        "Elastic    $15.00/month  extra usage is billed and the app keeps running  kirak instance-type elastic",
    ]
    method, url = client.request.call_args.args[:2]
    assert (method, url.endswith("/api/projects/42/deploy/instance-type")) == ("GET", True)


def test_an_included_instance_says_its_type_follows_the_plan(tmp_path):
    result, _ = _run(tmp_path, [], (200, INCLUDED))
    assert "follows the plan" in result.output and "Switch to" not in result.output


def test_a_switch_asks_with_the_price_then_posts_it(tmp_path):
    with patch("kirak.cli.commands.instance_type.typer.confirm", return_value=True) as confirm:
        result, client = _run(tmp_path, ["elastic"], (200, ESSENTIAL_EXTRA), (202, SWITCHED))
    assert result.exit_code == 0, result.output
    assert "$15.00/month" in confirm.call_args.args[0]
    assert client.request.call_args.args[0] == "POST"
    assert client.request.call_args.kwargs["json"] == {"size": "elastic"}
    assert result.stdout.splitlines() == [
        "ok     Switched to Elastic at $15.00/month.",
        "       The app is redeploying with up to 10 replicas: this takes a few minutes."]


def test_saying_no_changes_nothing(tmp_path):
    with patch("kirak.cli.commands.instance_type.typer.confirm", return_value=False):
        result, client = _run(tmp_path, ["elastic"], (200, ESSENTIAL_EXTRA))
    assert result.exit_code == 1 and "Cancelled. Nothing was changed." in result.output
    assert [c.args[0] for c in client.request.call_args_list] == ["GET"]


@pytest.mark.parametrize("abort", ["typer", "click"])
def test_ctrl_c_at_the_question_is_cancelled_exit_130(tmp_path, abort):
    """typer.confirm raises Typer's own Abort, which was reported as a failed command (exit 1)."""
    import click
    import typer

    raised = typer.Abort() if abort == "typer" else click.exceptions.Abort()
    with patch("kirak.cli.commands.instance_type.typer.confirm", side_effect=raised):
        result, client = _run(tmp_path, ["elastic"], (200, ESSENTIAL_EXTRA))
    assert result.exit_code == 130, result.output
    assert "Cancelled. Nothing was changed." in result.output and "command_failed" not in result.output
    assert [c.args[0] for c in client.request.call_args_list] == ["GET"]


def test_yes_switches_without_asking_and_json_needs_it(tmp_path):
    result, client = _run(tmp_path, ["elastic", "--yes", "--json"], (200, ESSENTIAL_EXTRA), (202, SWITCHED))
    assert json.loads(result.output)["data"]["instance_type"] == "Elastic"

    (tmp_path / "again").mkdir()
    refused, client = _run(tmp_path / "again", ["elastic", "--json"], (200, ESSENTIAL_EXTRA))
    body = json.loads(refused.output)
    assert (refused.exit_code, body["problems"][0]["code"]) == (1, "CONFIRMATION_NEEDED")
    assert [c.args[0] for c in client.request.call_args_list] == ["GET"]


def test_without_a_terminal_it_does_not_prompt(tmp_path):
    result, client = _run(tmp_path, ["elastic"], (200, ESSENTIAL_EXTRA), stdin_tty=False)
    assert result.exit_code != 0 and "--yes" in result.output
    assert [c.args[0] for c in client.request.call_args_list] == ["GET"]


def test_a_short_wallet_prints_the_shortfall_and_the_top_up_link(tmp_path):
    short = {"message": "Wallet balance does not cover a Elastic instance's reserve.", "shortfall": "2.50",
             "checkout_url": "https://pay.example/1"}
    result, _ = _run(tmp_path, ["elastic", "--yes", "--json"], (200, ESSENTIAL_EXTRA), (402, short))
    problem = json.loads(result.output)["problems"][0]
    assert (result.exit_code, problem["code"]) == (1, "WALLET_SHORT")
    assert "$2.50 is missing" in problem["message"] and "https://pay.example/1" in problem["message"]


def test_a_developer_whose_owner_is_short_is_told_to_ask_the_owner(tmp_path):
    short = {"message": "Ask the owner to top it up."}
    result, _ = _run(tmp_path, ["elastic", "--yes"], (200, ESSENTIAL_EXTRA), (402, short))
    assert result.exit_code != 0 and "Ask the owner" in result.output


def test_an_included_instance_is_refused_before_anything_is_sent(tmp_path):
    result, client = _run(tmp_path, ["elastic", "--yes", "--json"], (200, INCLUDED))
    problem = json.loads(result.output)["problems"][0]
    assert (result.exit_code, problem["code"]) == (1, "INCLUDED_INSTANCE") and "follows the plan" in problem["message"]
    assert [c.args[0] for c in client.request.call_args_list] == ["GET"]


def test_the_type_it_has_is_refused(tmp_path):
    result, _ = _run(tmp_path, ["essential", "--yes", "--json"], (200, ESSENTIAL_EXTRA))
    problem = json.loads(result.output)["problems"][0]
    assert (result.exit_code, problem["code"]) == (1, "SAME_TYPE") and "Essential already" in problem["message"]


def test_a_type_it_cannot_switch_to_is_unknown_type(tmp_path):
    result, _ = _run(tmp_path, ["huge", "--yes", "--json"], (200, ESSENTIAL_EXTRA))
    problem = json.loads(result.output)["problems"][0]
    assert (result.exit_code, problem["code"]) == (1, "UNKNOWN_TYPE") and "elastic" in problem["message"]


def test_studio_s_refusal_is_shown(tmp_path):
    result, _ = _run(tmp_path, ["elastic", "--yes", "--json"], (200, ESSENTIAL_EXTRA),
                     (409, {"error": "DEPLOY_IN_PROGRESS",
                            "message": "A deploy is running: switch the type after it finishes"}))
    problem = json.loads(result.output)["problems"][0]
    assert (result.exit_code, problem["code"]) == (1, "DEPLOY_IN_PROGRESS")
    assert "A deploy is running" in problem["message"]


@pytest.mark.parametrize("status, code", [(409, "NOT_DEPLOYED"), (409, "INSTANCE_LIMIT"), (400, "UNKNOWN_TYPE")])
def test_studio_s_code_reaches_the_switch(tmp_path, status, code):
    result, _ = _run(tmp_path, ["elastic", "--yes", "--json"], (200, ESSENTIAL_EXTRA),
                     (status, {"error": code, "message": "Studio's reason"}))
    problem = json.loads(result.output)["problems"][0]
    assert (result.exit_code, problem["code"], problem["message"]) == (1, code, "Studio's reason")


def test_a_free_app_has_no_type(tmp_path):
    result, _ = _run(tmp_path, ["--json"], (409, {"error": "NOT_DEPLOYABLE",
                                                  "message": "Only a deployed paid app is Essential or Elastic"}))
    problem = json.loads(result.output)["problems"][0]
    assert (result.exit_code, problem["code"]) == (1, "NOT_DEPLOYABLE")


def test_it_needs_a_login(tmp_path):
    result, _ = _run(tmp_path, [], token=None)
    assert result.exit_code != 0 and "kirak login" in result.output


def test_it_needs_a_deployed_project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text('{"name": "test"}')
    with patch("kirak.cli.deploy.client.get_token", return_value="tok_abc"):
        result = runner.invoke(_app, ["instance-type", "--dir", str(root)])
    assert result.exit_code != 0 and "kirak deploy" in result.output


def test_the_projects_only_instance_is_named_to_studio(tmp_path):
    from tests.test_cli.project_files import PRODUCTION

    result, client = _run(tmp_path, ["--json"], (200, ESSENTIAL_EXTRA))
    assert result.exit_code == 0, result.output
    assert client.request.call_args.kwargs["params"] == {"instance_id": PRODUCTION}


def test_with_several_instances_one_must_be_named(tmp_path):
    from tests.test_cli.project_files import PRODUCTION, STAGING

    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text('{"name": "test"}')
    write_studio_file(root, "42", {PRODUCTION: {"name": "production", "type": "essential"},
                                   STAGING: {"name": "staging", "type": "elastic"}})
    client = _studio((200, ESSENTIAL_EXTRA))
    with patch("kirak.cli.deploy.client.get_token", return_value="tok"), patch("httpx.Client", return_value=client):
        refused = runner.invoke(_app, ["instance-type", "--json", "--dir", str(root)])
        named = runner.invoke(_app, ["instance-type", "--instance", "staging", "--json", "--dir", str(root)])

    assert refused.exit_code == 1
    assert [p["code"] for p in json.loads(refused.stdout)["problems"]] == ["INSTANCE_REQUIRED"]
    assert named.exit_code == 0, named.output
    assert client.request.call_args.kwargs["params"] == {"instance_id": STAGING}

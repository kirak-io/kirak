# SPDX-License-Identifier: Apache-2.0
import json
from unittest.mock import MagicMock, patch

import httpx
import pytest
from typer.testing import CliRunner

from kirak.cli import _app
from tests.test_cli.project_files import PRODUCTION, STAGING, write_studio_file

runner = CliRunner()

_RESULT = {
    "project_id": 42,
    "state": "validated",
    "step": "done",
    "version": 3,
    "url": "https://my-app-7xf2a1.kirak.dev",
    "created_at": "2026-10-22T17:00:00Z",
    "finished_at": "2026-10-22T17:00:42Z",
    "problems": [],
    "warnings": [{"code": "MISSING_KEYS", "message": "No secrets found"}],
    "error": None,
}

_FAILED_RESULT = {
    **_RESULT,
    "state": "rejected",
    "step": "validating",
    "version": None,
    "url": None,
    "finished_at": "2026-10-22T17:00:05Z",
    "warnings": [],
    "error": {"code": "VALIDATION_FAILED", "message": "Bundle has errors", "details": {"reason": "errors_found"}},
}


def _make_project(tmp_path, with_state: bool = False):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text('{"name": "test"}')
    if with_state:
        write_studio_file(root, "42")
    return root


def _mock_response(status_code: int, body: object) -> MagicMock:
    mock = MagicMock(spec=httpx.Response)
    mock.status_code = status_code
    mock.json.return_value = body
    return mock


def _patched_client(status_code: int, body: object) -> MagicMock:
    client = MagicMock()
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    client.request.return_value = _mock_response(status_code, body)
    return client


def test_logs_command_requires_deploy_state(tmp_path):
    root = _make_project(tmp_path)
    result = runner.invoke(_app, ["logs", "--dir", str(root)])
    assert result.exit_code != 0


def test_logs_command_requires_auth(tmp_path):
    root = _make_project(tmp_path, with_state=True)
    with patch("kirak.cli.deploy.client.get_token", return_value=None):
        result = runner.invoke(_app, ["logs", "--dir", str(root)])
    assert result.exit_code != 0


def test_logs_command_renders_state_and_url(tmp_path):
    root = _make_project(tmp_path, with_state=True)
    with patch("kirak.cli.deploy.client.get_token", return_value="tok_abc"), \
         patch("httpx.Client") as mock_cls:
        mock_cls.return_value = _patched_client(200, {"data": _RESULT})
        result = runner.invoke(_app, ["logs", "--dir", str(root)])
    assert result.exit_code == 0
    assert "validated" in result.output
    assert "my-app-7xf2a1.kirak.dev" in result.output


def test_logs_command_renders_warnings(tmp_path):
    root = _make_project(tmp_path, with_state=True)
    with patch("kirak.cli.deploy.client.get_token", return_value="tok_abc"), \
         patch("httpx.Client") as mock_cls:
        mock_cls.return_value = _patched_client(200, {"data": _RESULT})
        result = runner.invoke(_app, ["logs", "--dir", str(root)])
    assert result.exit_code == 0
    assert result.stdout.splitlines() == [
        "State:    validated",
        "Version:  3",
        "URL:      https://my-app-7xf2a1.kirak.dev",
        "Started:  2026-10-22T17:00:00Z",
        "Finished: 2026-10-22T17:00:42Z",
        "",
        "warn   No secrets found",
    ]


@pytest.mark.parametrize("source, shown", [("studio", "From:     Studio (Deploy button)"),
                                           ("cli", "From:     kirak deploy")])
def test_logs_names_where_the_deploy_came_from(tmp_path, source, shown):
    root = _make_project(tmp_path, with_state=True)
    with patch("kirak.cli.deploy.client.get_token", return_value="tok_abc"), \
         patch("httpx.Client") as mock_cls:
        mock_cls.return_value = _patched_client(200, {"data": {**_RESULT, "source": source}})
        text = runner.invoke(_app, ["logs", "--dir", str(root)])
        data = json.loads(runner.invoke(_app, ["logs", "--json", "--dir", str(root)]).stdout)["data"]
    assert text.stdout.splitlines()[:2] == ["State:    validated", shown]
    assert data["source"] == source


def test_logs_command_renders_error(tmp_path):
    root = _make_project(tmp_path, with_state=True)
    with patch("kirak.cli.deploy.client.get_token", return_value="tok_abc"), \
         patch("httpx.Client") as mock_cls:
        mock_cls.return_value = _patched_client(200, {"data": _FAILED_RESULT})
        result = runner.invoke(_app, ["logs", "--dir", str(root)])
    assert result.exit_code == 0
    assert "rejected" in result.output
    assert "VALIDATION_FAILED" in result.output
    assert "errors_found" in result.output


def test_logs_command_json_envelope(tmp_path):
    root = _make_project(tmp_path, with_state=True)
    with patch("kirak.cli.deploy.client.get_token", return_value="tok_abc"), \
         patch("httpx.Client") as mock_cls:
        mock_cls.return_value = _patched_client(200, {"data": _RESULT})
        result = runner.invoke(_app, ["logs", "--json", "--dir", str(root)])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["ok"] is True
    assert data["data"]["state"] == "validated"


def test_logs_command_uses_deploy_api_path(tmp_path):
    root = _make_project(tmp_path, with_state=True)
    with patch("kirak.cli.deploy.client.get_token", return_value="tok_abc"), \
         patch("httpx.Client") as mock_cls:
        mock_cls.return_value = _patched_client(200, {"data": _RESULT})
        runner.invoke(_app, ["logs", "--dir", str(root)])
    url = mock_cls.return_value.request.call_args[0][1]
    assert "/api/deploy/projects/42/logs" in url


def test_logs_command_404_from_studio(tmp_path):
    root = _make_project(tmp_path, with_state=True)
    with patch("kirak.cli.deploy.client.get_token", return_value="tok_abc"), \
         patch("httpx.Client") as mock_cls:
        mock_cls.return_value = _patched_client(404, {})
        result = runner.invoke(_app, ["logs", "--dir", str(root)])
    assert result.exit_code != 0


_APP_FAILED_RESULT = {
    **_RESULT,
    "state": "failed",
    "step": "deploying",
    "url": None,
    "warnings": [],
    "error": {"code": "DEPLOY_FAILED", "message": "Version 3 is saved but did not go live",
              "details": {"reason": "START_FAILED", "logs": [
                  {"timestamp": "2026-11-17T10:00:00Z", "level": "ERROR",
                   "message": "ModuleNotFoundError: No module named 'pandas'"}]}},
}


def _get(mock_cls):
    return mock_cls.return_value.request.call_args


def test_deploy_id_asks_for_that_job(tmp_path):
    root = _make_project(tmp_path, with_state=True)
    with patch("kirak.cli.deploy.client.get_token", return_value="tok_abc"), \
         patch("httpx.Client") as mock_cls:
        mock_cls.return_value = _patched_client(200, {"data": _RESULT})
        result = runner.invoke(_app, ["logs", "--deploy", "1234", "--dir", str(root)])
    assert result.exit_code == 0
    assert _get(mock_cls).kwargs["params"] == {"job_id": "1234"}


def test_without_deploy_id_asks_for_the_newest(tmp_path):
    root = _make_project(tmp_path, with_state=True)
    with patch("kirak.cli.deploy.client.get_token", return_value="tok_abc"), \
         patch("httpx.Client") as mock_cls:
        mock_cls.return_value = _patched_client(200, {"data": _RESULT})
        runner.invoke(_app, ["logs", "--dir", str(root)])
    # The newest deploy of the project's only instance
    assert _get(mock_cls).kwargs["params"] == {"instance_id": PRODUCTION}


def test_an_unknown_deploy_id_says_so(tmp_path):
    root = _make_project(tmp_path, with_state=True)
    with patch("kirak.cli.deploy.client.get_token", return_value="tok_abc"), \
         patch("httpx.Client") as mock_cls:
        mock_cls.return_value = _patched_client(404, {"error": "JOB_NOT_FOUND",
                                                      "message": "No such deployment for this project"})
        result = runner.invoke(_app, ["logs", "--deploy", "9", "--json", "--dir", str(root)])
    problem = json.loads(result.output)["problems"][0]
    assert result.exit_code == 1
    assert problem == {"severity": "error", "code": "JOB_NOT_FOUND", "message": "No such deployment for this project",
                       "file": "", "path": ""}


def _answers(*bodies):
    """An httpx.Client whose requests get these 200 bodies in turn."""
    client = _patched_client(200, None)
    client.request.side_effect = [_mock_response(200, body) for body in bodies]
    return client


def test_a_job_not_final_is_read_from_the_job_endpoint_too(tmp_path):
    root = _make_project(tmp_path, with_state=True)
    queued = {**_RESULT, "state": "queued", "step": "queued", "version": None, "finished_at": None}
    retrying = {"job_id": "j1", "project_id": "42", "state": "queued", "step": "queued", "version": None,
                "url": None, "problems": [], "warnings": [], "accepted_data_loss": [], "error": None, "retrying": True}
    with patch("kirak.cli.deploy.client.get_token", return_value="tok_abc"), \
         patch("httpx.Client") as mock_cls:
        mock_cls.return_value = _answers({"data": queued}, {"data": retrying})
        result = runner.invoke(_app, ["logs", "--deploy", "j1", "--json", "--dir", str(root)])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)["data"]
    assert data["retrying"] is True and data["created_at"] == _RESULT["created_at"]
    assert mock_cls.return_value.request.call_args.args[1].endswith("/api/deploy/jobs/j1")


def test_a_job_the_scheduler_gave_up_on_reports_intake_failed(tmp_path):
    root = _make_project(tmp_path, with_state=True)
    queued = {**_RESULT, "state": "queued", "step": "queued", "version": None, "finished_at": None}
    gave_up = {"state": "failed", "step": "queued", "error": {"code": "INTAKE_FAILED", "message": "Send it again"},
               "retrying": False}
    with patch("kirak.cli.deploy.client.get_token", return_value="tok_abc"), \
         patch("httpx.Client") as mock_cls:
        mock_cls.return_value = _answers({"data": queued}, {"data": gave_up})
        result = runner.invoke(_app, ["logs", "--deploy", "j1", "--json", "--dir", str(root)])
    data = json.loads(result.output)["data"]
    assert data["state"] == "failed" and data["error"]["code"] == "INTAKE_FAILED"
    assert data["records"][-1]["message"] == "INTAKE_FAILED: Send it again"


def test_a_finished_job_and_the_newest_are_read_from_the_logs_endpoint_only(tmp_path):
    root = _make_project(tmp_path, with_state=True)
    queued = {**_RESULT, "state": "queued", "step": "queued"}
    with patch("kirak.cli.deploy.client.get_token", return_value="tok_abc"), \
         patch("httpx.Client") as mock_cls:
        mock_cls.return_value = _answers({"data": _RESULT})
        runner.invoke(_app, ["logs", "--deploy", "j1", "--dir", str(root)])
        assert mock_cls.return_value.request.call_count == 1
        mock_cls.return_value = _answers({"data": queued})
        runner.invoke(_app, ["logs", "--dir", str(root)])
        assert mock_cls.return_value.request.call_count == 1


def test_deploy_id_is_passed_to_studio_as_it_is(tmp_path):
    root = _make_project(tmp_path, with_state=True)
    with patch("kirak.cli.deploy.client.get_token", return_value="tok_abc"), \
         patch("httpx.Client") as mock_cls:
        mock_cls.return_value = _patched_client(200, {"data": _RESULT})
        result = runner.invoke(_app, ["logs", "--deploy", "0193f7a2-6c1e-7b4d-9a2f-3e8c5d1b7a90", "--dir", str(root)])
    assert result.exit_code == 0
    assert _get(mock_cls).kwargs["params"] == {"job_id": "0193f7a2-6c1e-7b4d-9a2f-3e8c5d1b7a90"}


def test_mcp_blank_deploy_id_is_refused(tmp_path):
    from kirak.cli.commands.logs import logs_facts
    from kirak.core.problems import UsageError

    root = _make_project(tmp_path, with_state=True)
    with pytest.raises(UsageError) as refused:
        logs_facts(root, "  ")
    assert refused.value.code == "BAD_DEPLOY_ID"


def test_records_list_every_stage(tmp_path):
    from kirak.cli.commands.logs import deploy_records

    data = {**_APP_FAILED_RESULT, "problems": [{"severity": "warning", "code": "W1", "message": "minor"}],
            "warnings": [{"code": "MISSING_KEYS", "message": "No secrets found"}]}
    records = deploy_records(data)
    assert [r["stage"] for r in records] == ["validate", "deploy", "deploying", "runtime"]
    assert records[0] == {"timestamp": "2026-10-22T17:00:42Z", "stage": "validate", "level": "warning",
                          "message": "[W1] minor"}
    assert records[2]["message"] == "DEPLOY_FAILED: Version 3 is saved but did not go live"
    assert records[3] == {"timestamp": "2026-11-17T10:00:00Z", "stage": "runtime", "level": "error",
                          "message": "ModuleNotFoundError: No module named 'pandas'"}


def test_a_successful_deploy_has_only_its_warnings_as_records(tmp_path):
    from kirak.cli.commands.logs import deploy_records

    assert [r["stage"] for r in deploy_records(_RESULT)] == ["deploy"]


def test_json_carries_the_records(tmp_path):
    root = _make_project(tmp_path, with_state=True)
    with patch("kirak.cli.deploy.client.get_token", return_value="tok_abc"), \
         patch("httpx.Client") as mock_cls:
        mock_cls.return_value = _patched_client(200, {"data": _APP_FAILED_RESULT})
        result = runner.invoke(_app, ["logs", "--json", "--dir", str(root)])
    data = json.loads(result.output)["data"]
    assert data["error"]["details"]["logs"][0]["message"].startswith("ModuleNotFoundError")
    assert data["records"][-1]["stage"] == "runtime"


def test_text_prints_the_app_output(tmp_path):
    root = _make_project(tmp_path, with_state=True)
    with patch("kirak.cli.deploy.client.get_token", return_value="tok_abc"), \
         patch("httpx.Client") as mock_cls:
        mock_cls.return_value = _patched_client(200, {"data": _APP_FAILED_RESULT})
        result = runner.invoke(_app, ["logs", "--dir", str(root)])
    assert "App output (last 1 lines):" in result.output
    assert "No module named 'pandas'" in result.output


def test_a_failed_deploy_prints_an_error_block_and_the_app_output(tmp_path):
    root = _make_project(tmp_path, with_state=True)
    with patch("kirak.cli.deploy.client.get_token", return_value="tok_abc"), \
         patch("httpx.Client") as mock_cls:
        mock_cls.return_value = _patched_client(200, {"data": _APP_FAILED_RESULT})
        result = runner.invoke(_app, ["logs", "--dir", str(root)])
    assert result.exit_code == 0
    assert result.stdout.splitlines() == [
        "State:    failed",
        "Step:     deploying",
        "Version:  3",
        "Started:  2026-10-22T17:00:00Z",
        "Finished: 2026-10-22T17:00:42Z",
        "",
        "error  Version 3 is saved but did not go live",
        "       Reason: START_FAILED",
        "       Code: DEPLOY_FAILED",
        "",
        "App output (last 1 lines):",
        "  2026-11-17T10:00:00Z ERROR ModuleNotFoundError: No module named 'pandas'",
    ]


def test_validation_problems_print_as_labelled_lines(tmp_path):
    from kirak.cli.commands.logs import _render_logs
    from kirak.cli.output import echo
    from kirak.core.redact import Redactor

    data = {**_FAILED_RESULT, "problems": [
        {"severity": "error", "code": "UNKNOWN_MODEL", "message": "No model 'Post'", "file": "kirak.json"},
        {"severity": "warning", "code": "W1", "message": "minor"}]}
    with patch("typer.echo") as printed:
        echo(_render_logs(data), Redactor())
    text = printed.call_args.args[0]
    assert "error  No model 'Post' (kirak.json)\n       Code: UNKNOWN_MODEL\nwarn   minor\n" in text
    assert "error  Bundle has errors\n       Reason: errors_found\n       Code: VALIDATION_FAILED" in text


def test_the_app_output_is_dimmed_on_a_terminal():
    from rich.console import Console

    from kirak.cli.commands.logs import _render_logs

    console = Console(force_terminal=True, color_system="standard", width=200)
    with console.capture() as captured:
        console.print(_render_logs(_APP_FAILED_RESULT))
    assert "\x1b[2mApp output (last 1 lines):" in captured.get()


def test_follow_prints_each_step_with_a_label(tmp_path):
    from kirak.cli.commands import logs

    root = _make_project(tmp_path, with_state=True)
    answers = [{"state": "queued", "step": "queued"}, {"state": "validating", "step": "building"},
               {**_RESULT}]
    with patch("kirak.cli.deploy.client.get_token", return_value="tok_abc"), \
         patch.object(logs, "_studio_get", side_effect=lambda *a, **k: dict(answers.pop(0))), \
         patch.object(logs, "FOLLOW_INTERVAL_SECONDS", 0):
        result = runner.invoke(_app, ["logs", "--follow", "--dir", str(root)])
    assert result.exit_code == 0, result.output
    # The words of the deploy's own step list, not Studio's state and step names
    assert result.stderr.splitlines()[:3] == [
        "hint   Waiting to start", "hint   Starting your app (building the image)", "ok     Deployed"]


@pytest.mark.parametrize("answer, line", [
    ({"state": "validating", "step": ""}, "hint   Deploying"),  # a Studio deploy: no step
    ({"state": "validating", "step": "migration"}, "hint   Checking database changes"),
    ({"state": "rejected", "step": "validating"}, "error  Refused"),
    ({"state": "failed", "step": "deploying"}, "error  Failed"),
])
def test_follow_says_each_state_in_words(tmp_path, answer, line):
    from kirak.cli.commands import logs

    root = _make_project(tmp_path, with_state=True)
    answers = [answer, {**_RESULT}]
    with patch("kirak.cli.deploy.client.get_token", return_value="tok_abc"), \
         patch.object(logs, "_studio_get", side_effect=lambda *a, **k: dict(answers.pop(0)) if answers else {**_RESULT}), \
         patch.object(logs, "FOLLOW_INTERVAL_SECONDS", 0):
        result = runner.invoke(_app, ["logs", "--follow", "--dir", str(root)])
    assert result.stderr.splitlines()[0] == line


def test_follow_polls_until_the_deploy_stops(tmp_path):
    from kirak.cli.commands import logs

    root = _make_project(tmp_path, with_state=True)
    answers = [{"state": "queued", "step": "queued"}, {"state": "validating", "step": "building"},
               {"state": "validating", "step": "building"}, {"state": "validated", "step": "done", "version": 4}]
    seen, slept = [], []
    with patch.object(logs, "_studio_get", side_effect=lambda *a, **k: dict(answers.pop(0))):
        data, problems = logs.follow_facts(root, None, lambda d: seen.append(d["state"]),
                                           sleep=slept.append)
    assert data["state"] == "validated" and data["version"] == 4 and problems == []
    assert seen == ["queued", "validating", "validated"]  # the repeated answer is not printed again
    assert len(slept) == 3


def test_follow_gives_up_after_the_timeout(tmp_path):
    from kirak.cli.commands import logs
    from kirak.core.problems import CommandError

    root = _make_project(tmp_path, with_state=True)
    times = iter([0, logs.FOLLOW_TIMEOUT_SECONDS + 1])
    with patch.object(logs, "_studio_get", return_value={"state": "validating", "step": "building"}):
        with pytest.raises(CommandError) as stopped:
            logs.follow_facts(root, None, lambda d: None, sleep=lambda s: None,
                              clock=lambda: next(times))
    assert stopped.value.code == "FOLLOW_TIMEOUT"


def test_app_logs(tmp_path):
    root = _make_project(tmp_path, with_state=True)
    body = {"data": {"project_id": 42, "lines": [
        {"timestamp": "2026-11-17 10:00:00", "level": "INFO", "logger": "app", "message": "hello", "request_id": None}]}}
    with patch("kirak.cli.deploy.client.get_token", return_value="tok_abc"), \
         patch("httpx.Client") as mock_cls:
        mock_cls.return_value = _patched_client(200, body)
        result = runner.invoke(_app, ["logs", "--app", "--lines", "20", "--json", "--dir", str(root)])
    assert result.exit_code == 0
    assert "/api/deploy/projects/42/app-logs" in _get(mock_cls)[0][1]
    assert _get(mock_cls).kwargs["params"] == {"lines": 20, "instance_id": PRODUCTION}
    data = json.loads(result.output)["data"]
    assert data["records"] == [{"timestamp": "2026-11-17 10:00:00", "stage": "runtime", "level": "info",
                                "message": "hello"}]


def test_app_logs_on_edge_show_studios_message(tmp_path):
    root = _make_project(tmp_path, with_state=True)
    body = {"error": "APP_LOGS_UNSUPPORTED", "message": "Edge instances have no app logs"}
    with patch("kirak.cli.deploy.client.get_token", return_value="tok_abc"), \
         patch("httpx.Client") as mock_cls:
        mock_cls.return_value = _patched_client(501, body)
        result = runner.invoke(_app, ["logs", "--app", "--json", "--dir", str(root)])
    problem = json.loads(result.output)["problems"][0]
    assert problem["code"] == "APP_LOGS_UNSUPPORTED" and "Edge" in problem["message"]


def test_app_cannot_be_combined_with_follow(tmp_path):
    root = _make_project(tmp_path, with_state=True)
    result = runner.invoke(_app, ["logs", "--app", "--follow", "--dir", str(root)])
    assert result.exit_code != 0


def test_logs_command_401_says_the_session_expired(tmp_path, monkeypatch):
    monkeypatch.delenv("KIRAK_API_KEY", raising=False)
    root = _make_project(tmp_path, with_state=True)
    with patch("kirak.cli.deploy.client.get_token", return_value="tok_old"), \
         patch("httpx.Client") as mock_cls:
        mock_cls.return_value = _patched_client(401, {"error": "NOT_LOGGED_IN"})
        result = runner.invoke(_app, ["logs", "--json", "--dir", str(root)])
    problem = json.loads(result.output)["problems"][0]
    assert problem["code"] == "SESSION_EXPIRED"
    assert problem["message"] == "Session expired. Run `kirak login` to re-authenticate."


# --- The instance a read is about ---

_TWO = {PRODUCTION: {"name": "production", "type": "essential"}, STAGING: {"name": "staging", "type": "elastic"}}


def _two_instances(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text('{"name": "test"}')
    write_studio_file(root, "42", _TWO)
    return root


@pytest.mark.parametrize("args, params", [
    (["logs", "--instance", "staging"], {"instance_id": STAGING}),
    (["logs", "--app", "--lines", "20", "--instance", "staging"], {"lines": 20, "instance_id": STAGING}),
])
def test_instance_names_the_one_read(tmp_path, args, params):
    root = _two_instances(tmp_path)
    with patch("kirak.cli.deploy.client.get_token", return_value="tok_abc"), \
         patch("httpx.Client") as mock_cls:
        mock_cls.return_value = _patched_client(200, {"data": {**_RESULT, "lines": []}})
        result = runner.invoke(_app, [*args, "--json", "--dir", str(root)])
    assert result.exit_code == 0, result.output
    assert _get(mock_cls).kwargs["params"] == params


@pytest.mark.parametrize("args", [["logs"], ["logs", "--app"]])
def test_several_instances_need_one_named(tmp_path, args):
    root = _two_instances(tmp_path)
    with patch("kirak.cli.deploy.client.get_token", return_value="tok_abc"), \
         patch("httpx.Client") as mock_cls:
        mock_cls.return_value = _patched_client(200, {"data": _RESULT})
        result = runner.invoke(_app, [*args, "--json", "--dir", str(root)])
    assert result.exit_code == 1
    assert [p["code"] for p in json.loads(result.stdout)["problems"]] == ["INSTANCE_REQUIRED"]
    mock_cls.return_value.request.assert_not_called()


def test_a_job_id_names_its_own_instance(tmp_path):
    root = _two_instances(tmp_path)
    with patch("kirak.cli.deploy.client.get_token", return_value="tok_abc"), \
         patch("httpx.Client") as mock_cls:
        mock_cls.return_value = _patched_client(200, {"data": _RESULT})
        result = runner.invoke(_app, ["logs", "--deploy", "1234", "--json", "--dir", str(root)])
    assert result.exit_code == 0
    assert _get(mock_cls).kwargs["params"] == {"job_id": "1234"}

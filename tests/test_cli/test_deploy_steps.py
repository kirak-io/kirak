# SPDX-License-Identifier: Apache-2.0
"""The step list from the start of `kirak deploy`: the CLI's own steps before Studio's, a pause for each question, and
a list that is always closed before a result, a question or an error is printed."""
import asyncio
import io
import json
import re
import sys
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from rich.console import Console
from typer.testing import CliRunner

from kirak.cli import _app, output
from kirak.cli.auth import device_flow
from kirak.cli.commands.deploy import _prompter
from kirak.cli.deploy import client, machine_preview, menus
from kirak.cli.deploy.client import (
    STEP_DONE, STEP_EXTRACTING, STEP_PROJECT, STEP_SECRETS, STEP_STOPPED, STEP_STUDIO, STEP_UPLOAD, STUDIO_URL, DeployJobResponse,
    DeployResult, K1Error, K1JobError,
)
from kirak.cli.deploy.engine import execute_deploy
from kirak.cli.deploy.progress import StepList
from kirak.core.problems import error, warning
from tests.test_cli import test_deploy_agent
from tests.test_cli.project_files import PRODUCTION, PROJECT_ID
from tests.test_cli.test_deploy_agent import TWO, _deploy, _folder

runner = CliRunner()
REAL_FINISH = machine_preview.finish_claim_login

ONE = {PRODUCTION: TWO[PRODUCTION]}
PREVIEW = {"claim_token": "ct", "claim_code": "AAAA-BBBB", "preview_project_id": PROJECT_ID, "parent_version": "1"}
CLIENT = "kirak.cli.deploy.client"
STUDIO_CALLS = ("fetch_instances", "fetch_options", "create_draft", "push_env", "upload_deploy", "fetch_job")


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def _rows(steps):
    return [(label, text) for label, text, _style in steps.rows()]


def _live(clock=None):
    """(a live StepList, the stream it draws on)."""
    stream = io.StringIO()
    console = Console(file=stream, force_terminal=True, color_system=None, width=80)
    return StepList(live=True, console=console, clock=clock or Clock()), stream


def _took(name, seconds):
    began = datetime(2027, 1, 15, 8, 0, 0)
    return {"name": name, "started_at": f"{began:%Y-%m-%dT%H:%M:%SZ}",
            "finished_at": f"{began + timedelta(seconds=seconds):%Y-%m-%dT%H:%M:%SZ}"}


# ---- StepList

@pytest.mark.parametrize("live", [True, False])
def test_the_cli_s_steps_come_before_studio_s_and_no_row_is_repeated(live, capsys):
    """A first deploy pushes its secrets after the upload, so Studio's `extracting` arrives after them."""
    steps = _live()[0] if live else StepList(live=False, clock=Clock())
    for step in [STEP_PROJECT, STEP_STUDIO, STEP_STUDIO, STEP_UPLOAD, STEP_SECRETS, "extracting", "checking"]:
        steps(step, 0.0)
    steps.close(True)

    texts = ["Checking your project", "Contacting Kirak Studio", "Uploading your project", "Saving your secrets",
             "Checking your configuration"]
    assert _rows(steps) == [("ok", text + time) for text, time in zip(texts, ["  0s"] * 4 + [""])]
    assert capsys.readouterr().err.splitlines() == ([] if live else [f"{text}..." for text in texts])


def test_a_pause_marks_the_running_row_ok_and_the_next_step_starts_a_new_list():
    steps, stream = _live()
    steps(STEP_PROJECT, 0.0)
    steps(STEP_STUDIO, 0.0)
    steps.pause()

    assert _rows(steps) == [("ok", "Checking your project  0s"), ("ok", "Contacting Kirak Studio  0s")]
    drawn = stream.getvalue()
    steps.pause()
    assert stream.getvalue() == drawn, "nothing is drawn while the question is open"

    steps(STEP_STUDIO, 0.0)
    assert [text for _label, text in _rows(steps)] == ["Contacting Kirak Studio"]
    steps.close(False)


class Terminal(io.TextIOWrapper):
    def isatty(self):
        return True


def test_a_warning_during_the_live_list_gets_its_own_line(monkeypatch):
    """The local checks warn while the list runs; the row was drawn on the same line."""
    for name in ("NO_COLOR", "FORCE_COLOR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TERM", "xterm")
    screen = io.BytesIO()
    monkeypatch.setattr(sys, "stderr", Terminal(screen, encoding="utf-8", write_through=True))
    steps = StepList(live=True)
    steps(STEP_PROJECT, 0.0)
    steps._live.refresh()
    output.warn_line("no app models found")
    steps.close(True)

    erased_line_then_warning = r"\x1b\[2K(\x1b\[[0-9;]*m)*warn(\x1b\[[0-9;]*m)* +no app models found"
    assert re.search(erased_line_then_warning, screen.getvalue().decode())


def test_a_paused_list_has_no_live_display():
    steps, _stream = _live()
    steps(STEP_PROJECT, 0.0)
    display = steps._live
    assert display.is_started
    steps.pause()
    assert not display.is_started


def test_a_pause_or_a_close_without_a_list_does_nothing(capsys):
    steps = StepList(live=False)
    steps.pause()
    steps.close(True)

    assert steps.rows() == [] and capsys.readouterr().err == ""


def test_a_pause_after_a_stop_leaves_the_stopped_row_unmarked():
    steps = StepList(live=False)
    steps(STEP_UPLOAD, 0.0)
    steps(STEP_STOPPED, 1.0)
    steps.pause()

    assert _rows(steps) == [("", "Uploading your project")]


@pytest.mark.parametrize("live", [True, False])
def test_a_stop_before_any_studio_step_ends_the_list(live):
    steps = _live()[0] if live else StepList(live=False)
    steps(STEP_PROJECT, 0.0)
    steps(STEP_STOPPED, 1.0)

    assert _rows(steps) == [("", "Checking your project")] and steps._live is None


@pytest.mark.parametrize("ok, label", [(True, "ok"), (False, "")])
def test_close_marks_the_running_row_only_when_the_deploy_went_well(ok, label):
    steps, stream = _live()
    steps(STEP_PROJECT, 0.0)
    steps.close(ok)
    steps.close(not ok)

    assert _rows(steps)[0][0] == label
    assert "Done in" not in stream.getvalue()


def test_close_after_done_prints_nothing_more(capsys):
    steps = StepList(live=False, clock=Clock())
    steps(STEP_PROJECT, 0.0)
    steps(STEP_DONE, 1.0)
    steps.close(True)

    assert capsys.readouterr().err.splitlines() == ["Checking your project...", "Done in 0s."]


def test_a_second_upload_after_a_question_shows_its_row_again(capsys):
    steps = StepList(live=False)
    steps(STEP_UPLOAD, 0.0)
    steps(STEP_STOPPED, 1.0)
    steps(STEP_UPLOAD, 0.0)

    assert capsys.readouterr().err.splitlines() == ["Uploading your project..."] * 2


def test_the_upload_row_adds_the_cli_s_time_to_studio_s_and_counts_studio_s_once():
    """Studio's `extracting` runs before the first poll reports it: the CLI's part ends when the upload returns."""
    clock = Clock()
    steps = StepList(live=False, clock=clock)
    steps(STEP_PROJECT, 0.0)
    clock.now += 2
    steps(STEP_UPLOAD, 0.0)
    clock.now += 4
    steps.uploaded()
    clock.now += 3
    steps("extracting", 0.0)
    steps("checking", 0.0)
    steps.status({"step": "checking", "steps": [_took("extracting", 3)]})

    assert _rows(steps)[:2] == [("ok", "Checking your project  2s"), ("ok", "Uploading your project  7s")]


def test_a_first_deploy_s_secrets_row_leaves_out_the_wait_for_studio_s_first_answer():
    clock = Clock()
    steps = StepList(live=False, clock=clock)
    steps(STEP_UPLOAD, 0.0)
    steps.uploaded()
    steps(STEP_SECRETS, 0.0)
    clock.now += 1
    steps(STEP_EXTRACTING, 0.0)
    clock.now += 2
    steps(STEP_EXTRACTING, 0.0)
    steps("checking", 0.0)

    assert _rows(steps)[1] == ("ok", "Saving your secrets  1s")


def test_a_new_list_keeps_no_time_of_the_one_before():
    clock = Clock()
    steps = StepList(live=False, clock=clock)
    steps(STEP_UPLOAD, 0.0)
    clock.now += 5
    steps.uploaded()
    steps.status({"step": "checking", "steps": [_took("extracting", 3)]})
    steps(STEP_STOPPED, 1.0)
    steps(STEP_UPLOAD, 0.0)
    clock.now += 1
    steps.close(True)

    assert _rows(steps) == [("ok", "Uploading your project  1s")]


@pytest.mark.parametrize("end", [lambda steps: steps.pause(), lambda steps: steps(STEP_STOPPED, 1.0)])
def test_the_total_leaves_out_the_time_spent_at_a_question(end, capsys):
    clock = Clock()
    steps = StepList(live=False, clock=clock)
    steps(STEP_PROJECT, 0.0)
    end(steps)
    clock.now += 600
    steps(STEP_UPLOAD, 0.0)
    clock.now += 12
    steps(STEP_DONE, 1.0)

    assert capsys.readouterr().err.splitlines()[-1] == "Done in 12s."


# ---- the questions

def _questions(prompter):
    return {
        "choose_instance": lambda: prompter.choose_instance([{"id": "a", "name": "web", "target": "edge"}]),
        "name_instance": prompter.name_instance,
        "confirm_data_loss": lambda: prompter.confirm_data_loss(["table users"]),
        "replace_studio_changes": lambda: prompter.replace_studio_changes("git pull", None),
    }


@pytest.mark.parametrize("question", ["choose_instance", "name_instance", "confirm_data_loss",
                                      "replace_studio_changes"])
def test_each_question_pauses_the_list_before_it_reaches_the_terminal(tmp_path, question):
    calls = []
    steps = MagicMock()
    steps.pause.side_effect = lambda: calls.append("pause")
    prompter = _prompter(_folder(tmp_path), steps)
    with patch("kirak.cli.commands.deploy.output.echo", side_effect=lambda *_a, **_k: calls.append("shown")), \
            patch("kirak.cli.commands.deploy.typer.prompt", side_effect=lambda *_a, **_k: calls.append("asked") or "1"):
        _questions(prompter)[question]()

    assert calls[0] == "pause" and "asked" in calls
    assert all(calls[index - 1] == "pause" for index, call in enumerate(calls) if call != "pause")


# ---- the steps execute_deploy reports

async def _with_studio_faked(tmp_path, run, overrides=None, **kwargs):
    """What `run(root, **options)` returns, called where test_deploy_agent's _deploy calls execute_deploy: on a real
    folder with only the network faked."""
    async def instead(root, **options):
        return await run(root, **options), []

    with patch.object(test_deploy_agent, "execute_deploy", instead):
        result, _problems, _mocks, _root = await _deploy(tmp_path, overrides, **kwargs)
    return result


async def _reported(tmp_path, overrides=None, **kwargs):
    """(the steps execute_deploy reported, with the Studio calls made between them; its data; its problems)."""
    seen = []

    def recorded(name):
        call = getattr(client, name)

        async def record(*args, **named):
            seen.append(name)
            return await call(*args, **named)
        return record

    async def run(root, **options):
        with ExitStack() as stack:
            for name in STUDIO_CALLS:
                stack.enter_context(patch.object(client, name, recorded(name)))
            return await execute_deploy(root, progress_callback=lambda step, _fraction: seen.append(step), **options)

    data, problems = await _with_studio_faked(tmp_path, run, overrides, **kwargs)
    return seen, data, problems


async def test_a_redeploy_reports_each_step_before_its_request(tmp_path):
    seen, _data, _problems = await _reported(tmp_path, file_instances=ONE)

    assert seen == [STEP_PROJECT, STEP_STUDIO, "fetch_instances", STEP_SECRETS, "push_env", STEP_UPLOAD,
                    "upload_deploy", "fetch_instances"]


async def test_a_logged_in_first_deploy_contacts_studio_only_to_upload_and_saves_its_secrets_after_it(tmp_path):
    seen, _data, _problems = await _reported(tmp_path)

    # Studio's own step ends the secrets' time: its job runs since the upload
    assert seen[:6] == [STEP_PROJECT, STEP_UPLOAD, "upload_deploy", STEP_SECRETS,
                        "push_env", STEP_EXTRACTING]


async def test_a_first_preview_contacts_studio_only_to_upload(tmp_path):
    seen, _data, _problems = await _reported(tmp_path, logged_in=False)

    assert seen == [STEP_PROJECT, STEP_UPLOAD, "upload_deploy"]


async def test_a_first_preview_asks_studio_about_another_folder_s_preview(tmp_path):
    in_an_hour = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    machine_preview.remember(STUDIO_URL, "p0", tmp_path / "other", "https://studio.test/claim/x", in_an_hour, "ct-0")
    asked = []
    with patch.object(machine_preview, "studio_request", side_effect=lambda *_a, **_k: asked.append(1) or {}):
        seen, _data, problems = await _reported(tmp_path, logged_in=False)

    assert asked and seen == [STEP_PROJECT, STEP_STUDIO] and problems[-1].code == "PREVIEW_PENDING"


async def test_a_kept_claim_login_is_asked_about_under_its_own_step(tmp_path, monkeypatch):
    state = device_flow.DeviceFlowState("dc", "WXYZ-2345", "u", 3600, 5)
    device_flow.keep_device_code(state, STUDIO_URL)
    monkeypatch.setattr(machine_preview, "finish_claim_login", REAL_FINISH)
    monkeypatch.setattr(device_flow, "_poll_once", lambda *_args: (None, 5))
    seen, _data, _problems = await _reported(tmp_path, logged_in=False)

    assert seen == [STEP_PROJECT, STEP_STUDIO, STEP_UPLOAD, "upload_deploy"]


async def test_a_preview_s_redeploy_makes_no_request_before_its_secrets(tmp_path):
    seen, _data, _problems = await _reported(tmp_path, logged_in=False, deploy_state=PREVIEW)

    assert seen == [STEP_PROJECT, STEP_SECRETS, "push_env", STEP_UPLOAD, "upload_deploy"]


async def test_a_pending_job_is_asked_about_under_contacting_studio(tmp_path):
    seen, _data, _problems = await _reported(
        tmp_path, {f"{CLIENT}.fetch_job": AsyncMock(return_value={"state": "validated", "version": 2})},
        logged_in=False, deploy_state={**PREVIEW, "pending_job": "j0"})

    assert seen[:3] == [STEP_PROJECT, STEP_STUDIO, "fetch_job"]


async def test_after_a_menu_the_step_is_reported_again_before_each_request(tmp_path):
    seen = []

    def choose_instance(_rows):
        seen.append("question")
        return menus.NEW_INSTANCE

    prompter = MagicMock(choose_instance=choose_instance)
    prompter.name_instance.return_value = "qa"
    draft = AsyncMock(return_value={"id": "i9", "name": "qa"})
    steps, _data, _problems = await _reported(tmp_path, {f"{CLIENT}.create_draft": draft}, file_instances=TWO,
                                              prompter=prompter)

    assert len(seen) == 1
    assert steps[:7] == [STEP_PROJECT, STEP_STUDIO, "fetch_instances", STEP_STUDIO,
                         "create_draft", "fetch_instances", STEP_SECRETS]


async def test_without_secrets_there_is_no_secrets_step(tmp_path):
    seen, _data, _problems = await _reported(tmp_path, {
        "kirak.cli.deploy.env_push.collect_push_variables": MagicMock(return_value=({}, []))}, file_instances=ONE)

    assert STEP_SECRETS not in seen


async def test_a_preflight_error_stops_after_the_first_step(tmp_path):
    seen, data, _problems = await _reported(tmp_path, {
        "kirak.cli.deploy.engine.run_preflight": AsyncMock(return_value=[error("X", "no")])}, file_instances=ONE)

    assert data is None and seen == [STEP_PROJECT]


async def test_a_wrong_flag_combination_reports_no_step(tmp_path):
    seen, _data, problems = await _reported(tmp_path, size="large")

    assert [p.code for p in problems] == ["BAD_HOST"] and seen == []


async def test_a_refused_upload_stops_the_list_before_the_question_and_starts_it_again(tmp_path):
    ahead = K1Error("STUDIO_AHEAD", "Studio is ahead", commit_sha="b" * 40)
    job = DeployJobResponse(job_id="j1", version_id="", status_url="", project_id=PROJECT_ID)
    steps = StepList(live=False)
    asked = []

    def replace(_pull, _pr_url):
        steps.pause()
        asked.append(_rows(steps)[-1])
        return True

    seen, data, _problems = await _reported(tmp_path, {
        f"{CLIENT}.upload_deploy": AsyncMock(side_effect=[ahead, job]),
        "kirak.cli.deploy.conflict._is_ancestor": MagicMock(return_value=False),
        "kirak.cli.deploy.conflict._commit_exists": MagicMock(return_value=True),
    }, file_instances=ONE, prompter=MagicMock(replace_studio_changes=lambda *_args: True))
    assert data is not None
    assert seen[5:10] == [STEP_UPLOAD, "upload_deploy", STEP_STOPPED, STEP_UPLOAD, "upload_deploy"]

    # On the list itself: the refused upload is not `ok` while the question is open
    for step in seen[5:8:2]:
        steps(step, 0.0)
    assert replace("git pull", None) and asked == [("", "Uploading your project")]


async def test_a_data_loss_retry_reports_its_steps_afresh(tmp_path):
    refused = K1JobError("DATA_LOSS_BLOCKED", "drops", drops=["users"])
    done = DeployResult(project_id=PROJECT_ID, version_id="2", url="https://x.kirak.dev")
    seen, data, _problems = await _reported(tmp_path, {
        f"{CLIENT}.track_progress": AsyncMock(side_effect=[refused, done])}, file_instances=ONE,
        prompter=MagicMock(confirm_data_loss=lambda drops: True))

    assert data is not None and seen.count(STEP_PROJECT) == 2


# ---- the command

def _invoke(tmp_path, *args, **kwargs):
    """`kirak deploy` with only the network faked: click's result."""
    async def run(root):
        return await asyncio.to_thread(runner.invoke, _app, ["deploy", *args, "--dir", str(root)])

    return asyncio.run(_with_studio_faked(tmp_path, run, **kwargs))


REDEPLOY_LINES = ["Checking your project...", "Contacting Kirak Studio...", "Saving your secrets...",
                  "Uploading your project..."]


def test_json_writes_one_document_to_stdout_and_the_steps_to_stderr(tmp_path):
    result = _invoke(tmp_path, "--json", file_instances=ONE)

    assert json.loads(result.stdout)["ok"] is True
    assert result.stderr.splitlines() == REDEPLOY_LINES


def test_no_wait_ends_its_list_without_a_total(tmp_path):
    result = _invoke(tmp_path, "--no-wait", file_instances=ONE)

    assert result.exit_code == 0 and "Done in" not in result.stderr
    assert result.stderr.splitlines()[:4] == REDEPLOY_LINES


@pytest.mark.parametrize("problems, ok", [([], True), ([warning("W", "w")], True), ([error("E", "e")], False)])
def test_the_command_closes_the_list_before_it_prints_the_result(tmp_path, problems, ok):
    events = []
    root = _folder(tmp_path)
    data = {"status": "running", "job_id": "j1"}
    with patch.object(StepList, "close", lambda self, value: events.append(("close", value))), \
            patch("kirak.cli.deploy.engine.execute_deploy", new=AsyncMock(return_value=(data, problems))), \
            patch("kirak.cli.commands.deploy.output.echo", side_effect=lambda *_a, **_k: events.append("printed")):
        runner.invoke(_app, ["deploy", "--dir", str(root)])

    assert events[0] == ("close", ok) and "printed" in events


def test_ctrl_c_before_the_upload_ends_the_list_then_says_cancelled(tmp_path):
    root = _folder(tmp_path)
    closed = []

    def interrupted(_root, progress_callback, **_kwargs):
        progress_callback(STEP_PROJECT, 0.0)
        raise KeyboardInterrupt

    real_close = StepList.close
    with patch("kirak.cli.deploy.engine.execute_deploy", new=AsyncMock(side_effect=interrupted)), \
            patch.object(StepList, "close", lambda self, ok: (closed.append(ok), real_close(self, ok))[1]):
        result = runner.invoke(_app, ["deploy", "--dir", str(root)])

    assert closed == [False] and result.exit_code == 130
    assert result.stderr.splitlines() == ["Checking your project...", "Cancelled. Nothing was deployed."]


def test_the_upload_tells_the_list_its_time_ended(tmp_path):
    with patch.object(StepList, "uploaded", autospec=True) as uploaded:
        _invoke(tmp_path, file_instances=ONE)

    uploaded.assert_called_once()


async def test_the_mcp_tool_prints_nothing(tmp_path, capfd):
    from kirak.cli.mcp_dev.server import build_server

    async def run(root):
        return await build_server().call_tool("kirak_deploy", {"directory": str(root)})

    answer = await _with_studio_faked(tmp_path, run, file_instances=ONE)

    assert json.loads(answer.content[0].text)["ok"] is True
    assert tuple(capfd.readouterr()) == ("", "")


def test_ctrl_c_while_the_engine_is_imported_ends_the_list_and_says_cancelled(tmp_path, monkeypatch):
    """The engine's imports follow the first step, so they are part of what Ctrl+C can hit."""
    import builtins

    root = _folder(tmp_path)
    closed = []
    real_import = builtins.__import__

    def interrupted(name, *args, **kwargs):
        if name == "kirak.cli.deploy.engine":
            raise KeyboardInterrupt
        return real_import(name, *args, **kwargs)

    real_close = StepList.close
    monkeypatch.setattr(StepList, "close", lambda self, ok: (closed.append(ok), real_close(self, ok))[1])
    monkeypatch.setattr(builtins, "__import__", interrupted)
    result = runner.invoke(_app, ["deploy", "--dir", str(root)])
    monkeypatch.undo()

    assert closed == [False] and result.exit_code == 130
    assert result.stderr.splitlines() == ["Checking your project...", "Cancelled. Nothing was deployed."]


def test_a_wrong_flag_combination_prints_only_its_error(tmp_path):
    result = runner.invoke(_app, ["deploy", "--size", "large", "--dir", str(_folder(tmp_path))])

    assert result.exit_code == 1 and result.stderr.startswith("error  --size, --cloud and --region go with --type")

# SPDX-License-Identifier: Apache-2.0
"""The agent contract of `kirak deploy`.

The non-interactive path (--no-input, KIRAK_NO_INPUT, CI, --json), `data.needs` on the stops where the user must
choose, `next` on the stops with one command to run, `--no-wait`, CANCELLED and Ctrl+C."""
import json
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from typer.testing import CliRunner

from kirak.cli import _app
from kirak.cli.deploy import menus
from kirak.cli.deploy.client import DeployJobResponse, DeployResult, K1Error, K1JobError, PushedSecrets
from kirak.cli.deploy.engine import execute_deploy
from kirak.cli.deploy.state import load_deploy_state, save_deploy_state
from kirak.core.problems import Problem
from tests.test_cli.project_files import PRODUCTION, PROJECT_ID, STAGING, instance_list, studio_text, write_studio_file

runner = CliRunner()

TWO = {PRODUCTION: {"name": "production", "type": "essential"}, STAGING: {"name": "staging", "type": "elastic"}}
NEEDS_KEYS = {"code", "question", "choices"}
CHOICE_KEYS = {"label", "flags", "params", "available", "reason", "price", "run_first"}
def _job(project_json=None, claim_token=None) -> DeployJobResponse:
    return DeployJobResponse(job_id="j1", version_id="", status_url="", project_id=PROJECT_ID,
                             project_json=project_json, claim_token=claim_token)


def _folder(tmp_path: Path, file_instances=None, deploy_state=None) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text('{"name": "test"}')
    if file_instances is not None:
        write_studio_file(root, PROJECT_ID, file_instances)
    if deploy_state is not None:
        save_deploy_state(root, deploy_state)
    return root


BUNDLE_HASH = "b" * 64


async def _deploy(tmp_path: Path, overrides=None, file_instances=None, logged_in=True, deploy_state=None,
                  **kwargs):
    """execute_deploy on a real folder with the network faked: (data, problems, mocks by name, root)."""
    root = _folder(tmp_path, file_instances, deploy_state)
    bundle = tmp_path / "b.tar.gz"
    bundle.write_bytes(b"x")
    patches = {
        "kirak.cli.deploy.engine.run_preflight": AsyncMock(return_value=[]),
        "kirak.cli.auth.token_store.get_token": MagicMock(return_value="tok" if logged_in else None),
        "kirak.cli.deploy.git.get_git_metadata": MagicMock(return_value=None),
        "kirak.cli.deploy.bundler.build_bundle": MagicMock(return_value=(bundle, {"bundle_hash": BUNDLE_HASH}, [])),
        "kirak.cli.deploy.bundler.discard_bundle": MagicMock(),
        "kirak.cli.deploy.client.upload_deploy": AsyncMock(
            return_value=_job(studio_text(PROJECT_ID) if logged_in else None)),
        "kirak.cli.deploy.client.fetch_instances": AsyncMock(return_value=instance_list(PROJECT_ID, file_instances)),
        "kirak.cli.deploy.client.push_env": AsyncMock(return_value=PushedSecrets(saved=["A_KEY"])),
        "kirak.cli.deploy.env_push.collect_push_variables": MagicMock(return_value=({"A_KEY": "v"}, [])),
        "kirak.cli.deploy.client.track_progress": AsyncMock(
            return_value=DeployResult(project_id=PROJECT_ID, version_id="2", url="https://x.kirak.dev")),
        **(overrides or {}),
    }
    with ExitStack() as stack:
        for name, mock in patches.items():
            stack.enter_context(patch(name, mock))
        data, problems = await execute_deploy(root, **kwargs)
    return data, problems, {name.rsplit(".", 1)[1]: mock for name, mock in patches.items()}, root


def _assert_needs_shape(needs: dict, code: str) -> None:
    assert set(needs) == NEEDS_KEYS and needs["code"] == code and needs["question"]
    assert needs["choices"]
    for choice in needs["choices"]:
        assert set(choice) == CHOICE_KEYS


def _project(tmp_path: Path) -> Path:
    return _folder(tmp_path)


# ---- The non-interactive path

@pytest.mark.parametrize("args, env", [
    (["--no-input"], {}),
    ([], {"KIRAK_NO_INPUT": "1"}),
    ([], {"KIRAK_NO_INPUT": "true"}),
    ([], {"CI": "true"}),
    ([], {"CI": "1"}),
    (["--json"], {}),
])
def test_no_prompt_or_menu_runs_on_the_non_interactive_path(tmp_path, monkeypatch, args, env):
    """Some agent harnesses run commands under a PTY, where isatty() alone would offer a menu that hangs."""
    root = _project(tmp_path)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("KIRAK_NO_INPUT", raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with patch("kirak.cli.commands.deploy._terminal", return_value=True), \
            patch("kirak.cli.deploy.engine.execute_deploy", new=AsyncMock(return_value=({"url": "u"}, []))) as run:
        runner.invoke(_app, ["deploy", *args, "--dir", str(root)])
    assert run.call_args.kwargs["prompter"] is None


@pytest.mark.parametrize("value", ["0", "false", "no", ""])
def test_a_false_ci_value_keeps_the_terminal_menu(tmp_path, monkeypatch, value):
    root = _project(tmp_path)
    monkeypatch.delenv("KIRAK_NO_INPUT", raising=False)
    monkeypatch.setenv("CI", value)
    with patch("kirak.cli.commands.deploy._terminal", return_value=True), \
            patch("kirak.cli.deploy.engine.execute_deploy", new=AsyncMock(return_value=({"url": "u"}, []))) as run:
        runner.invoke(_app, ["deploy", "--dir", str(root)])
    assert run.call_args.kwargs["prompter"] is not None


@pytest.mark.parametrize("stdin, stderr, expected", [(True, True, True), (True, False, False), (False, True, False)])
def test_a_terminal_is_stdin_and_stderr_both(stdin, stderr, expected):
    from kirak.cli.commands.deploy import _terminal

    with patch("sys.stdin") as fake_in, patch("sys.stderr") as fake_err:
        fake_in.isatty.return_value = stdin
        fake_err.isatty.return_value = stderr
        assert _terminal() is expected


# ---- --force is gone

def test_force_is_not_an_option():
    result = runner.invoke(_app, ["deploy", "--force", "--help"])
    assert result.exit_code == 2


@pytest.mark.parametrize("answer", ["", "1"])
def test_the_data_loss_question_keeps_the_data_unless_told_otherwise(answer):
    """Enter cancels, and the first entry keeps the data."""
    shown = []
    prompter = menus.Prompter(lambda prompt: answer, shown.append)

    if answer:
        assert prompter.confirm_data_loss(["column customers.phone"]) is False
    else:
        with pytest.raises(menus.Cancelled):
            prompter.confirm_data_loss(["column customers.phone"])
    assert "column customers.phone" in str(shown[0].rows)


# ---- data.needs on the stops where the user must choose

@pytest.mark.asyncio
async def test_data_loss_blocked_offers_allow_data_loss_naming_the_drops(tmp_path):
    refusal = K1JobError("DATA_LOSS_BLOCKED", "This is a destructive migration", drops=["column customers.phone"])
    data, problems, _, _ = await _deploy(tmp_path, {"kirak.cli.deploy.client.track_progress":
                                                    AsyncMock(side_effect=refusal)}, file_instances={})

    assert problems[0].code == "DATA_LOSS_BLOCKED"
    _assert_needs_shape(data["needs"], "DATA_LOSS_BLOCKED")
    assert "column customers.phone" in data["needs"]["question"]
    [choice] = data["needs"]["choices"]
    assert choice["flags"] == ["--allow-data-loss"] and choice["params"] == {"allow_data_loss": True}


@pytest.mark.asyncio
async def test_studio_ahead_offers_git_pull_or_discarding(tmp_path):
    refusal = K1Error("STUDIO_AHEAD", "Studio is ahead", commit_sha="b" * 40)
    data, problems, _, _ = await _deploy(tmp_path, {
        "kirak.cli.deploy.client.upload_deploy": AsyncMock(side_effect=refusal),
        "kirak.cli.deploy.conflict._is_ancestor": MagicMock(return_value=False),
        "kirak.cli.deploy.conflict._commit_exists": MagicMock(return_value=True),
    }, file_instances={PRODUCTION: TWO[PRODUCTION]})

    assert [p.code for p in problems] == ["STUDIO_AHEAD"]
    _assert_needs_shape(data["needs"], "STUDIO_AHEAD")
    pull, discard = data["needs"]["choices"]
    assert pull["run_first"] == "git pull" and pull["flags"] == []
    assert discard["flags"] == ["--discard-studio-changes"] and discard["params"] == {"discard_studio_changes": True}


@pytest.mark.asyncio
async def test_instance_required_offers_each_instance_by_name(tmp_path):
    data, problems, mocks, _ = await _deploy(tmp_path, file_instances=TWO)

    assert [p.code for p in problems] == ["INSTANCE_REQUIRED"]
    assert [row["id"] for row in data["instances"]] == sorted(TWO)  # kept: additive
    _assert_needs_shape(data["needs"], "INSTANCE_REQUIRED")
    flags = sorted(choice["flags"] for choice in data["needs"]["choices"])
    assert flags == [["--instance", "production"], ["--instance", "staging"]]
    mocks["upload_deploy"].assert_not_awaited()


def test_instances_that_share_a_name_are_offered_by_id():
    from kirak.cli.deploy.engine import _instance_needs

    rows = [{"id": "a", "name": "web", "target": "essential"}, {"id": "b", "name": "web", "target": "elastic"}]
    assert [c["params"] for c in _instance_needs(rows)["choices"]] == [{"instance": "a"}, {"instance": "b"}]


# ---- Next on the stops with one command to run

@pytest.mark.asyncio
async def test_naming_an_instance_without_a_login_names_the_login(tmp_path, monkeypatch):
    monkeypatch.delenv("KIRAK_API_KEY", raising=False)
    _, problems, _, _ = await _deploy(tmp_path, logged_in=False, instance="staging")
    assert [(p.code, p.next) for p in problems] == [("NOT_LOGGED_IN", "kirak login --no-wait")]


@pytest.mark.asyncio
async def test_an_expired_login_names_the_login(tmp_path, monkeypatch):
    monkeypatch.delenv("KIRAK_API_KEY", raising=False)
    _, problems, _, _ = await _deploy(tmp_path, {"kirak.cli.deploy.client.fetch_instances": AsyncMock(
        side_effect=K1Error("SESSION_EXPIRED", "Your login expired"))}, file_instances={})
    assert [(p.code, p.next) for p in problems] == [("SESSION_EXPIRED", "kirak login --no-wait")]


@pytest.mark.asyncio
async def test_a_refused_api_key_offers_no_login(tmp_path, monkeypatch):
    monkeypatch.setenv("KIRAK_API_KEY", "k_live")
    _, problems, _, _ = await _deploy(tmp_path, {"kirak.cli.deploy.client.fetch_instances": AsyncMock(
        side_effect=K1Error("SESSION_EXPIRED", "Your login expired"))}, file_instances={})
    assert [(p.code, p.next) for p in problems] == [("SESSION_EXPIRED", "")]


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["JOB_TIMEOUT", "POLL_FAILED"])
async def test_a_deploy_the_cli_stopped_watching_names_its_logs(tmp_path, code):
    _, problems, _, _ = await _deploy(tmp_path, {"kirak.cli.deploy.client.track_progress": AsyncMock(
        side_effect=K1JobError(code, "may still be running"))}, file_instances={})
    assert [(p.code, p.next) for p in problems] == [(code, "kirak logs --deploy j1 --follow")]


@pytest.mark.asyncio
async def test_needs_attention_puts_the_settings_page_in_hint_and_names_the_rerun(tmp_path):
    url = "https://studio.kirak.io/projects/x/config?instance_id=s"
    refusal = K1JobError("NEEDS_ATTENTION", "This instance's settings need attention", missing=["K"],
                         settings_url=url)
    _, problems, _, _ = await _deploy(tmp_path, {"kirak.cli.deploy.client.track_progress":
                                                 AsyncMock(side_effect=refusal)}, file_instances=TWO,
                                      instance="staging")
    assert problems[0].code == "NEEDS_ATTENTION"
    assert url in problems[0].hint and problems[0].next == "kirak deploy --instance staging"


@pytest.mark.asyncio
async def test_deploy_ahead_names_the_pull_of_the_current_branch(tmp_path):
    refusal = K1Error("DEPLOY_AHEAD", "newer", commit_sha="c" * 40)
    _, problems, _, _ = await _deploy(tmp_path, {
        "kirak.cli.deploy.client.upload_deploy": AsyncMock(side_effect=refusal),
        "kirak.cli.deploy.git.get_git_metadata": MagicMock(return_value={"branch": "develop", "commit_sha": "d" * 40}),
        "kirak.cli.deploy.conflict._is_ancestor": MagicMock(return_value=False),
    }, file_instances={})
    assert problems[0].code == "DEPLOY_AHEAD"
    assert "git pull origin develop" in problems[0].message and "origin main" not in problems[0].message
    assert problems[0].next == "git pull origin develop"


# ---- 8.1 leftovers

@pytest.mark.asyncio
@pytest.mark.parametrize("code, kept", [
    ("JOB_NOT_FOUND", {}),  # the preview expired: start over, as the upload's PROJECT_NOT_FOUND does
    # claimed: log in. The job was not seen through, so the next deploy asks Studio for its version
    ("NOT_LOGGED_IN", {"parent_version": "1", "preview_project_id": PROJECT_ID, "pending_job": "j1"}),
])
async def test_a_claim_token_refused_while_polling_clears_the_claim_state(tmp_path, code, kept):
    state = {"preview_project_id": PROJECT_ID, "parent_version": "1", "claim_token": "ct", "claim_code": "AAAA-BBBB",
             "claim_url": "https://studio.kirak.io/claim/x"}
    _, problems, _, root = await _deploy(tmp_path, {"kirak.cli.deploy.client.track_progress": AsyncMock(
        side_effect=K1JobError(code, "refused"))}, logged_in=False, deploy_state=state)
    assert problems[0].code == code
    assert load_deploy_state(root) == kept


@pytest.mark.asyncio
async def test_the_data_loss_retry_of_a_first_deploy_does_not_warn_placement_ignored(tmp_path):
    """The upload of a first deploy wrote project.json, so its retry runs as a redeploy of the same project."""
    track = AsyncMock(side_effect=[K1JobError("DATA_LOSS_BLOCKED", "drops", drops=["users"]),
                                   DeployResult(project_id=PROJECT_ID, version_id="2", url="https://x.kirak.dev")])
    data, problems, mocks, _ = await _deploy(tmp_path, {"kirak.cli.deploy.client.track_progress": track},
                                             instance_type="edge",
                                             prompter=MagicMock(confirm_data_loss=lambda drops: True))
    assert data is not None and data.get("url")
    assert [p.code for p in problems] == []
    assert mocks["upload_deploy"].await_count == 2


# ---- CANCELLED

@pytest.mark.asyncio
async def test_a_declined_menu_is_cancelled(tmp_path):
    def decline(rows):
        raise menus.Cancelled()

    data, problems, mocks, _ = await _deploy(tmp_path, file_instances=TWO, prompter=MagicMock(choose_instance=decline))
    assert data is None
    assert [(p.code, p.message) for p in problems] == [("CANCELLED", "Cancelled. Nothing was deployed.")]
    mocks["upload_deploy"].assert_not_awaited()


@pytest.mark.asyncio
async def test_a_declined_data_loss_question_is_cancelled(tmp_path):
    refusal = K1JobError("DATA_LOSS_BLOCKED", "drops", drops=["users"])
    data, problems, mocks, _ = await _deploy(tmp_path, {"kirak.cli.deploy.client.track_progress":
                                                        AsyncMock(side_effect=refusal)}, file_instances={},
                                             prompter=MagicMock(confirm_data_loss=lambda drops: False))
    assert data is None and [p.code for p in problems] == ["CANCELLED"]
    assert mocks["upload_deploy"].await_count == 1


@pytest.mark.parametrize("answer", ["", "   "])
def test_an_empty_menu_answer_cancels(answer):
    with pytest.raises(menus.Cancelled):
        menus.Prompter(lambda prompt: answer, lambda renderable: None).number("Which?", [("a", ""), ("b", "")])


def test_a_menu_answer_out_of_range_is_asked_again():
    answers = iter(["9", "x", "2"])
    assert menus.Prompter(lambda prompt: next(answers), lambda renderable: None).number(
        "Which?", [("a", ""), ("b", ""), ("c", "")]) == 1


def test_cancelled_exits_1_with_its_line(tmp_path):
    root = _project(tmp_path)
    cancelled = Problem("error", "CANCELLED", "Cancelled. Nothing was deployed.")
    with patch("kirak.cli.deploy.engine.execute_deploy", new=AsyncMock(return_value=(None, [cancelled]))):
        result = runner.invoke(_app, ["deploy", "--dir", str(root)])
    assert result.exit_code == 1
    assert "Cancelled. Nothing was deployed." in result.output


def test_ctrl_c_before_the_upload_exits_130(tmp_path):
    root = _project(tmp_path)
    with patch("kirak.cli.deploy.engine.execute_deploy", new=AsyncMock(side_effect=KeyboardInterrupt)):
        result = runner.invoke(_app, ["deploy", "--dir", str(root)])
    assert result.exit_code == 130
    assert "Cancelled. Nothing was deployed." in result.output
    assert "Aborted" not in result.output


def _interrupted_after_upload(*args, **kwargs):
    kwargs["on_upload"]("j1")
    raise KeyboardInterrupt


def test_ctrl_c_after_the_upload_says_the_deploy_goes_on(tmp_path):
    root = _project(tmp_path)
    with patch("kirak.cli.deploy.engine.execute_deploy", new=AsyncMock(side_effect=_interrupted_after_upload)):
        result = runner.invoke(_app, ["deploy", "--dir", str(root)])
    assert result.exit_code == 130
    assert "continues in Studio" in result.output and "kirak logs --deploy j1 --follow" in result.output
    assert "Nothing was deployed" not in result.output


def test_ctrl_c_with_json_writes_the_envelope(tmp_path):
    root = _project(tmp_path)
    with patch("kirak.cli.deploy.engine.execute_deploy", new=AsyncMock(side_effect=_interrupted_after_upload)):
        result = runner.invoke(_app, ["deploy", "--json", "--dir", str(root)])
    assert result.exit_code == 130
    envelope = json.loads(result.stdout)
    [problem] = envelope["problems"]
    assert problem["code"] == "CANCELLED" and problem["next"] == "kirak logs --deploy j1 --follow"


@pytest.mark.parametrize("abort", ["typer", "click"])
def test_ctrl_c_at_a_prompt_is_an_interrupt_not_a_failure(tmp_path, abort):
    """Ctrl+C at a prompt raises Abort, which the facts runner would report as COMMAND_FAILED. Typer has its own copy
    of click, so typer.prompt raises typer.Abort, which is not click's."""
    import click
    import typer

    from kirak.cli.commands.deploy import _prompter
    from kirak.cli.deploy.progress import StepList

    prompter = _prompter(_project(tmp_path), StepList(live=False))
    raised = typer.Abort() if abort == "typer" else click.exceptions.Abort()
    with patch("kirak.cli.commands.deploy.typer.prompt", side_effect=raised):
        with pytest.raises(KeyboardInterrupt):
            prompter.number("Which?", [("a", "")])
        with pytest.raises(KeyboardInterrupt):
            prompter.confirm_data_loss(["users"])


# ---- --no-wait

@pytest.mark.asyncio
async def test_no_wait_returns_the_job_after_the_upload_and_the_secrets(tmp_path):
    data, problems, mocks, _ = await _deploy(tmp_path, file_instances={PRODUCTION: TWO[PRODUCTION]}, wait=False)

    mocks["track_progress"].assert_not_awaited()
    mocks["push_env"].assert_awaited()
    assert data["job_id"] == "j1" and data["project_id"] == PROJECT_ID and data["instance_id"] == PRODUCTION
    assert data["status"] == "running" and data["env_vars_pushed"] == ["A_KEY"]
    [running] = problems
    assert (running.code, running.severity, running.next) == ("DEPLOY_RUNNING", "warning",
                                                             "kirak logs --deploy j1 --json")


@pytest.mark.asyncio
async def test_no_wait_on_a_first_deploy_pushes_the_secrets_after_the_upload(tmp_path):
    data, problems, mocks, root = await _deploy(tmp_path, instance_type="edge", wait=False)

    mocks["push_env"].assert_awaited()
    assert data["job_id"] == "j1" and (root / ".kirak" / "project.json").exists()
    assert [p.code for p in problems] == ["DEPLOY_RUNNING"]


@pytest.mark.asyncio
async def test_no_wait_keeps_the_job_for_the_next_deploy(tmp_path):
    """The CLI does not see the version a --no-wait job saves, so the job is kept to ask Studio about next time."""
    _data, _problems, _mocks, root = await _deploy(tmp_path, file_instances={PRODUCTION: TWO[PRODUCTION]},
                                                   deploy_state={"parent_version": "3"}, wait=False)

    assert load_deploy_state(root) == {"parent_version": "3", "pending_job": "j1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("job, parent", [
    ({"state": "validated", "version": 4}, "4"),
    ({"state": "failed", "version": 4}, "4"),  # saved, then did not go live: still the parent
    ({"state": "validating", "version": 4}, "4"),
    ({"state": "validating", "version": None}, "3"),
    ({"state": "rejected", "version": None}, "3"),
])
async def test_the_next_deploy_takes_the_pending_jobs_version_as_parent(tmp_path, job, parent):
    """After `kirak deploy --no-wait`, the next deploy from the same folder sent the old parent and
    Studio refused it with DEPLOY_AHEAD, telling the user to deploy from where that version came from: this folder."""
    fetch_job = AsyncMock(return_value=job)
    _data, problems, mocks, root = await _deploy(
        tmp_path, {"kirak.cli.deploy.client.fetch_job": fetch_job}, file_instances={PRODUCTION: TWO[PRODUCTION]},
        deploy_state={"parent_version": "3", "pending_job": "j0"})

    fetch_job.assert_awaited_once()
    assert fetch_job.call_args.args[0] == "j0"
    assert mocks["build_bundle"].call_args.kwargs["parent_version"] == parent
    assert "pending_job" not in load_deploy_state(root)


@pytest.mark.asyncio
@pytest.mark.parametrize("code, kept", [("JOB_NOT_FOUND", False), ("STUDIO_UNREACHABLE", True)])
async def test_a_pending_job_studio_cannot_answer_for_does_not_stop_the_deploy(tmp_path, code, kept):
    """A job that is gone is forgotten; one Studio could not be asked about is kept for the next deploy."""
    fetch_job = AsyncMock(side_effect=K1Error(code, "no"))
    refused = AsyncMock(side_effect=K1Error("MOVE_IN_PROGRESS", "moving"))
    _data, _problems, mocks, root = await _deploy(
        tmp_path, {"kirak.cli.deploy.client.fetch_job": fetch_job, "kirak.cli.deploy.client.upload_deploy": refused},
        file_instances={PRODUCTION: TWO[PRODUCTION]}, deploy_state={"parent_version": "3", "pending_job": "j0"})

    assert mocks["build_bundle"].call_args.kwargs["parent_version"] == "3"
    assert ("pending_job" in load_deploy_state(root)) is kept


@pytest.mark.asyncio
async def test_a_committed_project_without_a_login_asks_for_one(tmp_path):
    """A folder with project.json and no login (a teammate's fresh clone) was sent as a new preview
    of that project, and Studio refused it with BAD_REQUEST "claim_code_hash is only for a first deploy"."""
    _data, problems, mocks, _root = await _deploy(tmp_path, file_instances={PRODUCTION: TWO[PRODUCTION]},
                                                  logged_in=False)

    mocks["upload_deploy"].assert_not_awaited()
    [problem] = problems
    assert problem.code == "NOT_LOGGED_IN" and problem.next == "kirak login --no-wait"
    assert PROJECT_ID in problem.message


def test_no_wait_exits_0_and_reaches_the_engine(tmp_path):
    root = _project(tmp_path)
    started = ({"status": "running", "job_id": "j1", "project_id": "p1"},
               [Problem("warning", "DEPLOY_RUNNING", "The deploy runs in Studio.", next="kirak logs --deploy j1 --json")])
    with patch("kirak.cli.deploy.engine.execute_deploy", new=AsyncMock(return_value=started)) as run:
        result = runner.invoke(_app, ["deploy", "--no-wait", "--dir", str(root)])
    assert result.exit_code == 0, result.output
    assert run.call_args.kwargs["wait"] is False
    assert "j1" in result.stdout and "kirak logs --deploy j1 --json" in result.output

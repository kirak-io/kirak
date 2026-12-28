# SPDX-License-Identifier: Apache-2.0
"""A logged-in deploy that cannot go live at once waits as a draft in Kirak Studio:
the upload's 202 has no job, and the user finishes the draft at its link."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from typer.testing import CliRunner

from kirak.cli import _app
from kirak.cli.deploy.client import (
    BearerAuth, ClaimTokenAuth, DraftWaiting, K1Error, K1JobError, PushedSecrets, upload_deploy,
)
from kirak.cli.deploy.state import load_deploy_state, load_project_state
from tests.test_cli.project_files import PRODUCTION, PROJECT_ID, STAGING, instance_list, studio_text
from tests.test_cli.test_deploy_agent import BUNDLE_HASH, TWO, _deploy, _folder, _job

runner = CliRunner()

DRAFT_URL = f"https://studio.kirak.io/projects/{PROJECT_ID}/instances?draft={STAGING}"
DRAFT = {STAGING: {"name": "staging", "type": "essential"}}
DRAFT_BODY = {"status": "draft_waiting", "reason": "purchase", "project_id": PROJECT_ID, "instance_id": STAGING,
              "instance_name": "staging", "draft_url": DRAFT_URL, "expires_at": "2099-12-24T10:00:00Z",
              "project_json": studio_text(PROJECT_ID, DRAFT)}
REASON_LINES = {
    "purchase": "Buy the instance in Kirak Studio",
    "choose_type": "Choose where it runs in Kirak Studio",
    "cloud_credentials": "Add your cloud's credentials in Kirak Studio",
    "a_reason_of_a_later_studio": "Finish it in Kirak Studio",
}
UPLOAD = "kirak.cli.deploy.client.upload_deploy"


def _waiting(**changes) -> DraftWaiting:
    return DraftWaiting(**{key: value for key, value in {**DRAFT_BODY, **changes}.items() if key != "status"})


def _drafted(**changes) -> dict:
    return {UPLOAD: AsyncMock(return_value=_waiting(**changes))}


async def _answered(tmp_path: Path, body, auth=BearerAuth("tok"), **kwargs):
    """upload_deploy's result for Studio's 202 `body`, and the request it sent."""
    sent = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.read())
        return httpx.Response(202, content=body if isinstance(body, bytes) else json.dumps(body).encode())

    bundle = tmp_path / "b.tar.gz"
    bundle.write_bytes(b"x")
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        return await upload_deploy(None, bundle, None, auth, _client=client, **kwargs), sent[0]


# ---- Studio's answer

async def test_the_upload_reads_the_draft_answer(tmp_path):
    draft, _ = await _answered(tmp_path, {"statusCode": 202, "status": "success", "data": DRAFT_BODY})

    assert draft == _waiting()


@pytest.mark.parametrize("data", [
    {}, None, [], {"project_id": PROJECT_ID}, {"job_id": None}, {"job_id": ""},
    {key: value for key, value in DRAFT_BODY.items() if key != "draft_url"},
    {key: value for key, value in DRAFT_BODY.items() if key != "instance_id"},
    {**DRAFT_BODY, "project_id": ""},
    {**DRAFT_BODY, "draft_url": "javascript:alert(1)"},
    {**DRAFT_BODY, "draft_url": "https://studio.kirak.io/\x1b[2J"},
    {**DRAFT_BODY, "status": "something_else"},
])
async def test_a_202_that_is_neither_a_job_nor_a_draft_is_a_studio_error(tmp_path, data):
    with pytest.raises(K1Error) as raised:
        await _answered(tmp_path, {"data": data})

    assert raised.value.code == "STUDIO_ERROR"


@pytest.mark.parametrize("body", [b"<html>", b"[]", b"\"text\""])
async def test_a_202_that_is_not_an_object_is_a_studio_error(tmp_path, body):
    with pytest.raises(K1Error) as raised:
        await _answered(tmp_path, body)

    assert raised.value.code == "STUDIO_ERROR"


async def test_an_unreadable_202_does_not_say_that_nothing_was_deployed(tmp_path):
    """Studio took the upload: what it does with it is not known."""
    with pytest.raises(K1Error) as raised:
        await _answered(tmp_path, {"data": {}})
    _data, problems, mocks, _root = await _deploy(tmp_path, {UPLOAD: AsyncMock(side_effect=raised.value)},
                                                  file_instances=DRAFT)

    [problem] = [p for p in problems if p.code == "STUDIO_ERROR"]
    assert "Nothing was deployed" not in problem.message + problem.hint
    assert "in Kirak Studio" in problem.hint and problem.next == ""
    mocks["track_progress"].assert_not_awaited()


async def test_studio_s_text_cannot_drive_the_terminal(tmp_path):
    body = {**DRAFT_BODY, "instance_name": "sta\x1b[2Jging\r\n", "reason": "x\x1b]0;t\x07", "expires_at": "\x1b[31msoon"}
    draft, _ = await _answered(tmp_path, {"data": body})

    assert (draft.instance_name, draft.reason, draft.expires_at) == ("sta[2Jging", "x]0;t", "[31msoon")


# ---- accepts_draft

async def test_accepts_draft_is_a_field_of_the_upload(tmp_path):
    _, sent = await _answered(tmp_path, {"data": DRAFT_BODY}, accepts_draft=True)
    assert b'name="accepts_draft"' in sent and b"\r\n\r\ntrue\r\n" in sent

    _, sent = await _answered(tmp_path, {"data": DRAFT_BODY})
    assert b"accepts_draft" not in sent


@pytest.mark.parametrize("file_instances", [None, {PRODUCTION: TWO[PRODUCTION]}])
async def test_a_logged_in_deploy_accepts_a_draft(tmp_path, file_instances):
    _, _, mocks, _ = await _deploy(tmp_path, file_instances=file_instances, instance_type=None if file_instances else "edge")

    assert mocks["upload_deploy"].call_args.kwargs["accepts_draft"] is True


@pytest.mark.parametrize("deploy_state", [None, {"preview_project_id": PROJECT_ID, "claim_token": "ct"}])
async def test_a_preview_never_accepts_a_draft(tmp_path, deploy_state):
    _, _, mocks, _ = await _deploy(tmp_path, logged_in=False, deploy_state=deploy_state)

    [upload] = mocks["upload_deploy"].call_args_list
    assert upload.args[3] is None or isinstance(upload.args[3], ClaimTokenAuth)
    assert not upload.kwargs.get("accepts_draft")


async def test_the_retry_of_an_upload_accepts_a_draft_too(tmp_path):
    refusal = K1Error("STUDIO_AHEAD", "Studio is ahead", commit_sha="b" * 40)
    upload = AsyncMock(side_effect=[refusal, _waiting()])
    data, _, _, _ = await _deploy(tmp_path, {UPLOAD: upload}, file_instances=DRAFT,
                                  prompter=MagicMock(replace_studio_changes=lambda pull, url: True))

    assert data["status"] == "draft_waiting"
    assert [call.kwargs["accepts_draft"] for call in upload.call_args_list] == [True, True]


# ---- What the deploy does with a draft

async def test_a_first_deploy_that_waits_pushes_the_secrets_and_keeps_its_project(tmp_path):
    order = []
    upload = AsyncMock(side_effect=lambda *_a, **_k: order.append("upload") or _waiting())
    push = AsyncMock(side_effect=lambda *_a, **_k: order.append("push") or PushedSecrets(saved=["A_KEY"], kept=["B"]))
    on_upload = MagicMock()
    data, problems, mocks, root = await _deploy(
        tmp_path, {UPLOAD: upload, "kirak.cli.deploy.client.push_env": push}, instance_type="edge", on_upload=on_upload)

    assert order == ["upload", "push"]
    assert push.call_args.args[0] == PROJECT_ID and push.call_args.args[3] == STAGING
    assert load_project_state(root)["project_id"] == PROJECT_ID
    assert "pending_job" not in (load_deploy_state(root) or {})
    mocks["track_progress"].assert_not_awaited()
    on_upload.assert_not_called()  # no job runs: Ctrl+C has nothing to follow
    assert [p.code for p in problems] == ["DRAFT_WAITING"]
    assert data == {"status": "draft_waiting", "reason": "purchase", "project_id": PROJECT_ID, "instance_id": STAGING,
                    "instance_name": "staging", "draft_url": DRAFT_URL, "expires_at": "2099-12-24T10:00:00Z",
                    "env_vars_pushed": ["A_KEY"], "env_vars_kept": ["B"], "gitignore_updated": True}


async def test_a_rerun_replaces_the_draft_it_goes_to(tmp_path):
    overrides = {**_drafted(), "kirak.cli.deploy.client.fetch_instances": AsyncMock(
        return_value=instance_list(PROJECT_ID, DRAFT, status="draft"))}
    data, problems, mocks, _ = await _deploy(tmp_path, overrides, file_instances=DRAFT)

    assert mocks["upload_deploy"].call_args.kwargs["instance_id"] == STAGING
    mocks["push_env"].assert_awaited_once()
    assert data["draft_url"] == DRAFT_URL and [p.code for p in problems] == ["DRAFT_WAITING"]


# ---- The deploy after the draft: the user finished it in Studio, so the CLI saw no job and no version

async def test_an_upload_that_waits_is_remembered(tmp_path):
    _, _, _, root = await _deploy(tmp_path, _drafted(), instance_type="edge")

    assert load_deploy_state(root) == {"draft_bundle": BUNDLE_HASH}


async def test_a_newer_upload_to_the_draft_is_remembered_instead(tmp_path):
    _, _, mocks, root = await _deploy(tmp_path, _drafted(), file_instances=DRAFT,
                                      deploy_state={"parent_version": "3", "draft_bundle": "a" * 64})

    assert mocks["upload_deploy"].call_args.kwargs["built_on_bundle"] == "a" * 64
    assert load_deploy_state(root) == {"parent_version": "3", "draft_bundle": BUNDLE_HASH}


async def test_the_next_deploy_names_it_until_a_version_is_known(tmp_path):
    _, problems, mocks, root = await _deploy(tmp_path, file_instances=DRAFT, deploy_state={"draft_bundle": "a" * 64})

    assert mocks["upload_deploy"].call_args.kwargs["built_on_bundle"] == "a" * 64 and problems == []
    assert load_deploy_state(root) == {"parent_version": "2"}


async def test_a_refused_deploy_still_remembers_it(tmp_path):
    refusal = AsyncMock(side_effect=K1Error("DEPLOY_IN_PROGRESS", "busy"))
    _, _, _, root = await _deploy(tmp_path, {UPLOAD: refusal}, file_instances=DRAFT,
                                  deploy_state={"draft_bundle": "a" * 64})

    assert load_deploy_state(root) == {"draft_bundle": "a" * 64}


async def test_a_deploy_without_a_login_names_none(tmp_path):
    _, _, mocks, _ = await _deploy(tmp_path, logged_in=False, deploy_state={"draft_bundle": "a" * 64})

    assert "built_on_bundle" not in mocks["upload_deploy"].call_args.kwargs


async def test_the_upload_s_name_is_a_field_of_the_request(tmp_path):
    _, sent = await _answered(tmp_path, {"data": DRAFT_BODY}, built_on_bundle="a" * 64)
    assert b'name="built_on_bundle"' in sent and b"a" * 64 in sent

    _, sent = await _answered(tmp_path, {"data": DRAFT_BODY})
    assert b"built_on_bundle" not in sent


async def test_no_wait_gives_the_draft_result(tmp_path):
    data, problems, _, _ = await _deploy(tmp_path, _drafted(), file_instances=DRAFT, wait=False)

    assert data["status"] == "draft_waiting" and [p.code for p in problems] == ["DRAFT_WAITING"]


async def test_a_new_instance_without_a_type_waits_as_a_draft(tmp_path):
    from kirak.cli.deploy.menus import NEW_INSTANCE

    create = AsyncMock(return_value={"id": STAGING, "name": "staging", "status": "draft"})
    prompter = MagicMock(choose_instance=lambda rows: NEW_INSTANCE, name_instance=lambda: "staging")
    data, problems, mocks, _ = await _deploy(
        tmp_path, {**_drafted(reason="choose_type"), "kirak.cli.deploy.client.create_draft": create},
        file_instances={PRODUCTION: TWO[PRODUCTION]}, choose=True, prompter=prompter)

    assert create.call_args.args[2:4] == (None, "staging")
    sent = mocks["upload_deploy"].call_args.kwargs
    assert sent["instance_id"] == STAGING and sent["accepts_draft"] is True and "host" not in sent
    assert data["reason"] == "choose_type" and [p.code for p in problems] == ["DRAFT_WAITING"]


async def test_a_failed_secrets_push_is_a_warning_beside_the_draft(tmp_path):
    overrides = {**_drafted(), "kirak.cli.deploy.client.push_env": AsyncMock(side_effect=K1Error("STUDIO_ERROR", "no"))}
    data, problems, _, _ = await _deploy(tmp_path, overrides, instance_type="edge")

    assert [(p.code, p.severity) for p in problems] == [("ENV_PUSH_FAILED", "warning"), ("DRAFT_WAITING", "error")]
    assert data["draft_url"] == DRAFT_URL


@pytest.mark.parametrize("text", [None, "not json"])
async def test_a_new_project_s_draft_without_a_project_file_says_so_and_keeps_the_link(tmp_path, text):
    data, problems, _, root = await _deploy(tmp_path, _drafted(project_json=text), instance_type="edge")

    assert [p.code for p in problems] == ["PROJECT_JSON_INVALID", "DRAFT_WAITING"]
    assert "job" not in problems[0].message and "another project" in problems[0].message
    assert data["draft_url"] == DRAFT_URL and load_project_state(root) is None


async def test_a_redeploy_s_draft_without_a_project_file_is_a_warning(tmp_path):
    _, problems, _, _ = await _deploy(tmp_path, _drafted(project_json=None), file_instances=DRAFT)

    assert [(p.code, p.severity) for p in problems] == [("PROJECT_JSON_NOT_UPDATED", "warning"),
                                                        ("DRAFT_WAITING", "error")]


async def test_the_retry_after_a_data_loss_question_can_end_as_a_draft(tmp_path):
    refusal = K1JobError("DATA_LOSS_BLOCKED", "drops", drops=["table users"])
    data, problems, _, _ = await _deploy(
        tmp_path, {UPLOAD: AsyncMock(side_effect=[_job(), _waiting()]),
                   "kirak.cli.deploy.client.track_progress": AsyncMock(side_effect=refusal)},
        file_instances=DRAFT, prompter=MagicMock(confirm_data_loss=lambda drops: True))

    assert data["status"] == "draft_waiting" and [p.code for p in problems] == ["DRAFT_WAITING"]


# ---- What the user sees

def _run(tmp_path, monkeypatch, *args, **changes):
    """`kirak deploy` of a folder whose instance is a waiting draft, down to Studio's client."""
    monkeypatch.setenv("KIRAK_API_KEY", "the-login")
    root = _folder(tmp_path, DRAFT)
    with patch("kirak.cli.deploy.engine.run_preflight", AsyncMock(return_value=[])), \
            patch("kirak.cli.deploy.client.fetch_instances", AsyncMock(
                return_value=instance_list(PROJECT_ID, DRAFT, status="draft"))), \
            patch("kirak.cli.deploy.client.push_env", AsyncMock(return_value=PushedSecrets(
                saved=["A_KEY"], kept=["B_KEY"], refused=[{"name": "C_KEY", "reason": "empty"}]))), \
            patch("kirak.cli.deploy.env_push.collect_push_variables", return_value=({"A_KEY": "v"}, [])), \
            patch(UPLOAD, AsyncMock(return_value=_waiting(**changes))):
        return runner.invoke(_app, ["deploy", "--dir", str(root), *args])


@pytest.mark.parametrize("reason, line", REASON_LINES.items())
def test_each_reason_has_its_line_the_link_and_the_expiry(tmp_path, monkeypatch, reason, line):
    expires = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=48, seconds=30)
    result = _run(tmp_path, monkeypatch, reason=reason, expires_at=expires.strftime("%Y-%m-%dT%H:%M:%SZ"))

    assert result.exit_code == 1
    block = result.stderr[result.stderr.index("error  "):].splitlines()
    assert block == [
        "error  Uploaded to the draft instance 'staging': it waits for you in Kirak Studio.",
        f"       {line}: {DRAFT_URL}",
        "       Studio deploys it when you finish and emails you once it is live.",
        f"       It is deleted {expires.astimezone():%Y-%m-%d %H:%M} (in 48 h) unless finished.",
        "       Code: DRAFT_WAITING",
    ]


def test_the_secrets_the_draft_holds_are_listed(tmp_path, monkeypatch):
    result = _run(tmp_path, monkeypatch)

    assert "Secrets saved  A_KEY" in result.stdout and "B_KEY" in result.stdout and "C_KEY (empty)" in result.stdout
    assert "Your app is live" not in result.stdout


def test_the_last_step_is_ok_and_no_total_is_printed(tmp_path, monkeypatch):
    from kirak.cli.deploy.progress import StepList

    closed = []
    real_close = StepList.close
    monkeypatch.setattr(StepList, "close", lambda self, ok: (closed.append(ok), real_close(self, ok))[1])
    result = _run(tmp_path, monkeypatch)

    assert closed == [True] and "Done in" not in result.stderr
    assert "Starting your app" not in result.stderr


def test_a_draft_without_a_name_or_an_expiry(tmp_path, monkeypatch):
    result = _run(tmp_path, monkeypatch, instance_name="", expires_at=None)

    assert "error  Uploaded to a draft instance: it waits for you in Kirak Studio." in result.stderr
    assert "It is deleted" not in result.stderr


@pytest.mark.parametrize("extra", [[], ["--no-wait"]])
def test_the_json_result(tmp_path, monkeypatch, extra):
    result = _run(tmp_path, monkeypatch, "--json", *extra)
    answer = json.loads(result.stdout)

    assert result.exit_code == 1 and answer["ok"] is False
    assert answer["data"] == {
        "status": "draft_waiting", "reason": "purchase", "project_id": PROJECT_ID, "instance_id": STAGING,
        "instance_name": "staging", "draft_url": DRAFT_URL, "expires_at": "2099-12-24T10:00:00Z",
        "env_vars_pushed": ["A_KEY"], "env_vars_kept": ["B_KEY"],
        "env_vars_refused": [{"name": "C_KEY", "reason": "empty"}], "gitignore_updated": True}
    [problem] = answer["problems"]
    assert problem["code"] == "DRAFT_WAITING" and not problem.get("next") and DRAFT_URL in problem["hint"]


async def test_the_dev_mcp_tool_returns_the_draft_result(tmp_path, monkeypatch):
    from kirak.cli.mcp_dev.server import build_server

    monkeypatch.setenv("KIRAK_API_KEY", "the-login")
    root = _folder(tmp_path, DRAFT)
    with patch("kirak.cli.deploy.engine.run_preflight", AsyncMock(return_value=[])), \
            patch("kirak.cli.deploy.client.fetch_instances", AsyncMock(return_value=instance_list(PROJECT_ID, DRAFT))), \
            patch(UPLOAD, AsyncMock(return_value=_waiting())):
        answer = await build_server().call_tool("kirak_deploy", {"directory": str(root)})
    answer = json.loads(answer.content[0].text)

    assert answer["ok"] is False and [p["code"] for p in answer["problems"]] == ["DRAFT_WAITING"]
    assert (answer["data"]["draft_url"], answer["data"]["reason"]) == (DRAFT_URL, "purchase")


async def test_agents_are_told_to_hand_a_draft_to_the_user():
    from kirak.cli.commands.new import _AGENTS_MD
    from kirak.cli.mcp_dev.server import build_server

    [tool] = [tool for tool in await build_server().list_tools() if tool.name == "kirak_deploy"]
    for text in (_AGENTS_MD, tool.description):
        assert "DRAFT_WAITING" in text and "data.draft_url" in text


def test_kirak_logs_of_an_instance_never_deployed_says_that_a_draft_waits(tmp_path, monkeypatch):
    monkeypatch.setenv("KIRAK_API_KEY", "the-login")
    root = _folder(tmp_path, DRAFT)

    def gone(*_args, **_kwargs):
        raise K1Error("JOB_NOT_FOUND", "No such deployment for this project")

    with patch("kirak.cli.deploy.client.studio_request", side_effect=gone):
        newest = runner.invoke(_app, ["logs", "--dir", str(root)])
        named = runner.invoke(_app, ["logs", "--deploy", "j1", "--dir", str(root)])

    assert newest.exit_code == 1 and "Code: JOB_NOT_FOUND" in newest.stderr
    assert "A draft is not deployed until you finish it in Kirak Studio." in newest.stderr
    assert "draft" not in named.stderr

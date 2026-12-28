# SPDX-License-Identifier: Apache-2.0
"""Deploy refusals as error blocks (deploy/errors.py): cause, hint, next, and the code unchanged."""
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from kirak.cli.deploy.client import DeployJobResponse, DeployResult, K1Error, K1JobError
from kirak.cli.deploy.engine import execute_deploy
from tests.test_cli.project_files import instance_list, studio_text

CLAIM_URL = "https://studio.test/claim/u1"
# deploy.json of a preview deployed without a login and not claimed yet
PREVIEW_STATE = {"preview_project_id": "p1", "claim_token": "ct-abc", "claim_code": "ABCD-1234",
                 "claim_url": CLAIM_URL, "parent_version": "1"}
DEPLOYED_P1 = {"project_id": "p1", "instances": {"i1": {"name": "production", "type": "essential"}}}


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text('{"name": "test"}')
    return root


def _job() -> DeployJobResponse:
    return DeployJobResponse(job_id="j1", version_id="", status_url="", project_id="p1", project_json=studio_text("p1"))


async def _deploy(tmp_path, overrides=None, **kwargs):
    """execute_deploy with Studio faked; returns (data, problems, the mocks by name)."""
    root = _project(tmp_path)
    bundle = tmp_path / "b.tar.gz"
    bundle.write_bytes(b"x")
    patches = {
        "kirak.cli.deploy.engine.run_preflight": AsyncMock(return_value=[]),
        "kirak.cli.deploy.state.load_project_state": MagicMock(return_value=None),
        "kirak.cli.deploy.state.load_deploy_state": MagicMock(return_value={}),
        "kirak.cli.auth.token_store.get_token": MagicMock(return_value=None),
        "kirak.cli.deploy.git.get_git_metadata": MagicMock(return_value=None),
        "kirak.cli.deploy.bundler.build_bundle": MagicMock(return_value=(bundle, {}, [])),
        "kirak.cli.deploy.bundler.discard_bundle": MagicMock(),
        "kirak.cli.deploy.client.upload_deploy": AsyncMock(return_value=_job()),
        "kirak.cli.deploy.env_push.collect_push_variables": MagicMock(return_value=({}, None)),
        "kirak.cli.deploy.state.ensure_gitignored": MagicMock(),
        "kirak.cli.deploy.client.fetch_instances": AsyncMock(return_value=instance_list("p1")),
        "kirak.cli.deploy.state.save_deploy_state": MagicMock(),
        "kirak.cli.deploy.client.track_progress": AsyncMock(
            return_value=DeployResult(project_id="p1", version_id="2", url="https://x.kirak.dev")),
        **(overrides or {}),
    }
    with ExitStack() as stack:
        for name, mock in patches.items():
            stack.enter_context(patch(name, mock))
        data, problems = await execute_deploy(root, **kwargs)
    return data, problems, {name.rsplit(".", 1)[1]: mock for name, mock in patches.items()}


@pytest.fixture
def no_api_key(monkeypatch):
    monkeypatch.delenv("KIRAK_API_KEY", raising=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("api_key", [None, "kk_test"])
async def test_a_logged_in_deploy_of_an_unclaimed_preview_says_to_claim_it(tmp_path, monkeypatch, api_key):
    """Deployed logged out, then logged in (or KIRAK_API_KEY set): Studio does not let the account deploy a preview
    it does not own, and the CLI said "No such project" for the user's own live preview."""
    if api_key:
        monkeypatch.setenv("KIRAK_API_KEY", api_key)
    else:
        monkeypatch.delenv("KIRAK_API_KEY", raising=False)
    data, problems, mocks = await _deploy(tmp_path, {
        "kirak.cli.auth.token_store.get_token": MagicMock(return_value=api_key or "tok"),
        "kirak.cli.deploy.state.load_deploy_state": MagicMock(return_value=dict(PREVIEW_STATE)),
        "kirak.cli.deploy.client.fetch_instances": AsyncMock(side_effect=K1Error("PROJECT_NOT_FOUND", "No such project")),
    })

    assert data is None
    [problem] = problems
    assert problem.code == "PREVIEW_NOT_CLAIMED"
    assert "not claimed" in problem.message
    assert CLAIM_URL in problem.hint and "kirak deploy claim-code" in problem.hint
    assert "`kirak deploy` again" in problem.hint
    assert problem.next == "kirak deploy claim-code"
    mocks["upload_deploy"].assert_not_awaited()
    # The claim needs the code and the link: nothing is cleared
    mocks["save_deploy_state"].assert_not_called()


@pytest.mark.asyncio
async def test_a_preview_claimed_in_the_browser_deploys_from_the_same_folder(tmp_path, no_api_key):
    """Once claimed, the account owns it: the same folder (still no project.json) must deploy, not stop again."""
    data, problems, mocks = await _deploy(tmp_path, {
        "kirak.cli.auth.token_store.get_token": MagicMock(return_value="tok"),
        "kirak.cli.deploy.state.load_deploy_state": MagicMock(return_value=dict(PREVIEW_STATE)),
    })

    assert data is not None and not [p for p in problems if p.severity == "error"]
    mocks["upload_deploy"].assert_awaited_once()


@pytest.mark.asyncio
async def test_a_project_json_project_the_account_cannot_deploy_is_not_called_a_preview(tmp_path, no_api_key):
    data, problems, _ = await _deploy(tmp_path, {
        "kirak.cli.auth.token_store.get_token": MagicMock(return_value="tok"),
        "kirak.cli.deploy.state.load_project_state": MagicMock(return_value=DEPLOYED_P1),
        "kirak.cli.deploy.state.load_deploy_state": MagicMock(return_value=dict(PREVIEW_STATE)),
        "kirak.cli.deploy.client.fetch_instances": AsyncMock(side_effect=K1Error("PROJECT_NOT_FOUND", "No such project")),
    })

    [problem] = problems
    assert problem.code == "PROJECT_NOT_FOUND" and "project p1" in problem.message
    assert problem.next == "kirak login --no-wait"


PREVIEW = {"claim_token": "ct-abc", "claim_code": "ABCD-1234", "claim_url": CLAIM_URL, "parent_version": "1",
           "preview_project_id": "p1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", [
    {"kirak.cli.deploy.client.upload_deploy": AsyncMock(side_effect=K1Error("PROJECT_NOT_FOUND", "No such project",
                                                                            reason="expired"))},
    {"kirak.cli.deploy.client.track_progress": AsyncMock(side_effect=K1JobError("JOB_NOT_FOUND", "gone"))},
])
async def test_an_expired_preview_says_local_files_are_safe_and_how_to_keep_the_next(tmp_path, refusal):
    data, problems, mocks = await _deploy(tmp_path, {
        "kirak.cli.deploy.state.load_deploy_state": MagicMock(return_value=dict(PREVIEW)), **refusal})

    [problem] = problems
    assert problem.code in ("PROJECT_NOT_FOUND", "JOB_NOT_FOUND")
    assert "expired" in problem.message and "local files are not affected" in problem.message
    assert "`kirak login` first to keep it" in problem.hint
    assert problem.next == "kirak deploy"
    # The claim state is cleared, so the next run is a new preview
    _, saved = mocks["save_deploy_state"].call_args.args
    assert "claim_token" not in saved and "preview_project_id" not in saved


@pytest.mark.asyncio
async def test_a_claimed_preview_deployed_logged_out_says_to_log_in_as_the_owner(tmp_path, no_api_key):
    """Studio says the preview was claimed (reason `claimed`)."""
    data, problems, _ = await _deploy(tmp_path, {
        "kirak.cli.deploy.state.load_deploy_state": MagicMock(return_value=dict(PREVIEW)),
        "kirak.cli.deploy.client.upload_deploy": AsyncMock(side_effect=K1Error("NOT_LOGGED_IN", "claimed",
                                                                               reason="claimed")),
    })

    [problem] = problems
    assert (problem.code, problem.message) == ("NOT_LOGGED_IN", "This preview has been claimed into an account.")
    assert problem.hint == "Log in with the account that claimed it, then run `kirak deploy` again."
    assert problem.next == "kirak login --no-wait"


@pytest.mark.asyncio
async def test_a_token_that_is_not_the_projects_says_only_that(tmp_path, no_api_key):
    """A copied folder's token: Studio does not say whether the preview was claimed, so neither does the CLI."""
    data, problems, _ = await _deploy(tmp_path, {
        "kirak.cli.deploy.state.load_deploy_state": MagicMock(return_value=dict(PREVIEW)),
        "kirak.cli.deploy.client.upload_deploy": AsyncMock(side_effect=K1Error("NOT_LOGGED_IN", "bad token",
                                                                               reason="claim_token")),
    })

    [problem] = problems
    assert problem.code == "NOT_LOGGED_IN" and "another project" in problem.message
    assert "claimed" not in problem.message and "Log in" in problem.hint


def test_with_kirak_api_key_set_no_login_is_advised(monkeypatch):
    from kirak.cli.deploy.errors import claim_token_refused

    monkeypatch.setenv("KIRAK_API_KEY", "kk_test")
    problem = claim_token_refused()
    assert "log in" not in problem.hint.lower() and problem.next == ""


def test_the_claim_block_says_the_claim_page_offers_what_the_plan_allows():
    from kirak.cli.deploy.errors import preview_not_claimed

    assert "extra instance, an upgrade, or cancel" in preview_not_claimed(CLAIM_URL).hint


@pytest.mark.asyncio
async def test_a_studio_that_takes_no_deploy_without_a_login_says_to_log_in(tmp_path, no_api_key):
    text = "Deploys without a login are not enabled on this Studio"
    data, problems, _ = await _deploy(tmp_path, {
        "kirak.cli.deploy.client.upload_deploy": AsyncMock(side_effect=K1Error("STUDIO_UNAVAILABLE", text)),
    })

    [problem] = problems
    assert problem.code == "STUDIO_UNAVAILABLE" and problem.message == text
    assert "log in" in problem.hint
    assert problem.next == "kirak login --no-wait"


@pytest.mark.asyncio
async def test_a_login_that_expired_while_polling_says_the_deploy_may_still_finish(tmp_path, no_api_key):
    data, problems, _ = await _deploy(tmp_path, {
        "kirak.cli.auth.token_store.get_token": MagicMock(return_value="tok"),
        "kirak.cli.deploy.state.load_project_state": MagicMock(return_value=DEPLOYED_P1),
        "kirak.cli.deploy.client.track_progress": AsyncMock(side_effect=K1JobError("SESSION_EXPIRED", "Session expired")),
    })

    [problem] = problems
    assert problem.code == "SESSION_EXPIRED"
    assert "kirak logs --deploy j1" in problem.hint
    assert problem.next == "kirak login --no-wait"


def test_a_refused_kirak_api_key_gets_no_login_advice(monkeypatch):
    from kirak.cli.auth.token_store import session_expired_message
    from kirak.cli.deploy.errors import refusal

    monkeypatch.setenv("KIRAK_API_KEY", "kk_test")
    problem = refusal("SESSION_EXPIRED", session_expired_message())
    assert "KIRAK_API_KEY" in problem.message
    assert problem.hint == "" and problem.next == ""


@pytest.mark.asyncio
async def test_studio_out_of_reach_at_the_upload_says_the_live_app_is_safe(tmp_path):
    text = "Studio cannot be reached; nothing was deployed (upload failed 3 times: ConnectError)"
    data, problems, _ = await _deploy(tmp_path, {
        "kirak.cli.deploy.client.upload_deploy": AsyncMock(side_effect=K1Error("STUDIO_UNREACHABLE", text)),
    })

    [problem] = problems
    assert problem.message == text
    assert "live app is not affected" in problem.hint
    assert problem.next == "kirak deploy"


@pytest.mark.asyncio
@pytest.mark.parametrize("logged_in, advised", [(False, True), (True, False)])
async def test_only_a_preview_is_told_a_login_lifts_the_limit(tmp_path, no_api_key, logged_in, advised):
    limited = K1Error("RATE_LIMITED", "Too many deploys. Try again in 12 min.", retry_after=700)
    overrides = {"kirak.cli.deploy.client.upload_deploy": AsyncMock(side_effect=limited)}
    if logged_in:
        overrides["kirak.cli.auth.token_store.get_token"] = MagicMock(return_value="tok")
        overrides["kirak.cli.deploy.state.load_project_state"] = MagicMock(return_value=DEPLOYED_P1)
    data, problems, _ = await _deploy(tmp_path, overrides)

    [problem] = problems
    assert problem.message == "Too many deploys. Try again in 12 min."
    assert (problem.next == "kirak login --no-wait") is advised


@pytest.mark.asyncio
async def test_a_redeploy_to_a_named_instance_reruns_with_it(tmp_path):
    data, problems, _ = await _deploy(tmp_path, {
        "kirak.cli.auth.token_store.get_token": MagicMock(return_value="tok"),
        "kirak.cli.deploy.state.load_project_state": MagicMock(return_value=DEPLOYED_P1),
        "kirak.cli.deploy.client.upload_deploy": AsyncMock(side_effect=K1Error("STUDIO_UNREACHABLE", "down")),
    }, instance="production")

    assert problems[0].next == "kirak deploy --instance production"


def _job_refusal(code, message, **details):
    error = K1JobError(code, message)
    error.extra = details
    return {"kirak.cli.deploy.client.track_progress": AsyncMock(side_effect=error)}


@pytest.mark.asyncio
@pytest.mark.parametrize("details, says, next_command", [
    ({"reason": "START_FAILED", "saved_version": "4",
      "logs": [{"message": "ModuleNotFoundError: No module named 'pandas'"}]}, "dependencies", ""),
    ({"reason": "SMOKE_FAILED", "saved_version": "4", "logs": [{"message": "500 on /health"}]}, "output says why", ""),
    ({"reason": "OSError", "saved_version": "4"}, "Kirak's side, not in your project. Version 4 is saved",
     "kirak deploy"),
    ({"reason": "STOPPED", "saved_version": "4"}, "interrupted by Studio", "kirak deploy"),
    ({"reason": "WALLET_SHORT", "saved_version": "4"}, "Top up the wallet", ""),
    ({"reason": "INSTANCE_LIMIT", "saved_version": "4"}, "Upgrade the plan", ""),
])
async def test_a_failed_hand_off_says_whose_problem_it_is(tmp_path, details, says, next_command):
    data, problems, _ = await _deploy(tmp_path, _job_refusal("DEPLOY_FAILED", "Version 4 is saved but did not go live",
                                                             **details))

    problem = problems[-1]
    assert problem.code == "DEPLOY_FAILED"
    assert says in problem.hint
    assert problem.next == next_command


@pytest.mark.asyncio
async def test_a_failed_hand_off_on_the_users_own_server_points_at_the_server(tmp_path):
    dedicated = {"project_id": "p1", "instances": {"i1": {"name": "production", "type": "dedicated"}}}
    data, problems, _ = await _deploy(tmp_path, {
        "kirak.cli.auth.token_store.get_token": MagicMock(return_value="tok"),
        "kirak.cli.deploy.state.load_project_state": MagicMock(return_value=dedicated),
        "kirak.cli.deploy.client.fetch_instances": AsyncMock(return_value=instance_list("p1", {
            "i1": {"name": "production", "type": "dedicated"}})),
        **_job_refusal("DEPLOY_FAILED", "Version 4 is saved but did not go live", reason="OSError",
                       saved_version="4"),
    })

    [problem] = problems
    assert "your server" in problem.hint and "Kirak's side" not in problem.hint


@pytest.mark.asyncio
@pytest.mark.parametrize("details, says", [({}, "could not process"), ({"reason": "STOPPED"}, "before a version")])
async def test_intake_failed_says_to_deploy_again(tmp_path, details, says):
    data, problems, _ = await _deploy(tmp_path, _job_refusal("INTAKE_FAILED", "Studio gave up", **details))

    [problem] = problems
    assert says in problem.hint and problem.next == "kirak deploy"


@pytest.mark.asyncio
async def test_local_storage_on_edge_names_the_storage_instances(tmp_path):
    data, problems, _ = await _deploy(tmp_path, _job_refusal(
        "CONFIG_NOT_ALLOWED", "Local storage is not available on this instance", instances=["uploads", "media"]))

    [problem] = problems
    assert "uploads, media" in problem.hint and "storage.providers" in problem.hint


@pytest.mark.asyncio
@pytest.mark.parametrize("details, says", [({"saved_version": "7"}, "Version 7 is saved but is not live."),
                                           ({}, "No version was saved.")])
async def test_an_unknown_code_keeps_studios_message_and_says_whether_a_version_was_saved(tmp_path, details, says):
    data, problems, _ = await _deploy(tmp_path, _job_refusal("SOMETHING_NEW", "Studio's own words", **details))

    [problem] = problems
    assert (problem.code, problem.message) == ("SOMETHING_NEW", "Studio's own words")
    assert says in problem.hint and problem.next == ""


@pytest.mark.asyncio
async def test_an_unknown_code_at_the_upload_is_studios_message_alone(tmp_path):
    data, problems, _ = await _deploy(tmp_path, {
        "kirak.cli.deploy.client.upload_deploy": AsyncMock(side_effect=K1Error("SOMETHING_NEW", "Studio's own words")),
    })

    [problem] = problems
    assert (problem.code, problem.message, problem.hint, problem.next) == (
        "SOMETHING_NEW", "Studio's own words", "", "")


@pytest.mark.parametrize("code, extra, context, quoted", [
    ("DEPLOY_IN_PROGRESS", {}, {}, "run `kirak logs --follow`;"),
    ("DEPLOY_IN_PROGRESS", {"job_id": "j9"}, {}, "run `kirak logs --deploy j9 --follow`;"),
    ("DEPLOY_FAILED", {}, {}, "Run `kirak deploy` again later."),
    ("STUDIO_ERROR", {}, {}, "Run `kirak deploy` again later."),
    ("STUDIO_UNAVAILABLE", {}, {}, "Run `kirak deploy` again later."),
    ("NOT_LOGGED_IN", {}, {"job_id": "j9"}, "The deploy may still finish: `kirak logs --deploy j9`"),
    ("INSTANCE_NOT_FOUND", {}, {}, "`kirak deploy --instance NAME`"),
    ("BYOC_CLOUD_REFUSED", {}, {}, "Check the cloud's credentials in Kirak Studio"),
    ("VALIDATION_FAILED", {}, {}, "Fix what `kirak validate` reports"),
    ("UNSUPPORTED_KIRAK_VERSION", {}, {}, "(`kirak deploy` names it before it uploads), e.g. `pip install kirak==X`"),
])
def test_a_hint_quotes_the_commands_it_names(code, extra, context, quoted, monkeypatch):
    """CLI messages quote commands in backticks."""
    from kirak.cli.deploy.errors import Context, refusal

    monkeypatch.delenv("KIRAK_API_KEY", raising=False)
    assert quoted in refusal(code, "Studio's text", extra, Context(**context)).hint


def test_the_deploy_s_own_stops_quote_the_commands_they_name(monkeypatch):
    from kirak.cli.deploy import errors
    from kirak.cli.deploy.engine import MISSING_KEYS_HINT

    monkeypatch.delenv("KIRAK_API_KEY", raising=False)
    assert "run `kirak validate`." in errors.validation_failed(2).hint
    assert "Run `kirak deploy` to make a new one (`kirak login` first" in errors.preview_expired().hint
    assert "Log in with `kirak login`," in errors.claim_token_refused().hint
    assert "run `kirak env push`." in MISSING_KEYS_HINT


@pytest.mark.parametrize("code, extra, says, next_command", [
    ("DEPLOY_IN_PROGRESS", {}, "kirak logs --follow", "kirak logs --follow"),
    ("DEPLOY_IN_PROGRESS", {"job_id": "j9"}, "kirak logs --deploy j9 --follow", "kirak logs --deploy j9 --follow"),
    ("DEPLOY_IN_PROGRESS", {"source": "studio"}, "kirak logs --follow", "kirak logs --follow"),
    ("DEPLOY_IN_PROGRESS", {"source": "claim"}, "Deploy again in a minute or two", ""),  # Nothing to follow
    ("MOVE_IN_PROGRESS", {}, "A move can take some minutes", ""),
    ("WALLET_SHORT", {}, "Top up the wallet in Kirak Studio,", ""),
    ("WALLET_SHORT", {"url": "https://studio.test/billing"}, "(https://studio.test/billing)", ""),
    ("INSTANCE_LIMIT", {}, "Upgrade the plan or free an instance", ""),
    ("INSTANCE_LIMIT", {"url": "https://studio.test/billing"}, "Kirak Studio (https://studio.test/billing)", ""),
    ("DATABASE_QUOTA_EXCEEDED", {}, "Free space in the database", ""),
    ("DATABASE_QUOTA_EXCEEDED", {"url": "https://studio.test/billing"}, "(https://studio.test/billing)", ""),
    ("DEPLOY_FAILED", {"reason": "WALLET_SHORT", "url": "https://studio.test/billing"},
     "(https://studio.test/billing)", ""),
    ("BUNDLE_TOO_LARGE", {}, "Move or delete large files", ""),
    ("PAYLOAD_TOO_LARGE", {}, "Move or delete large files", ""),
    ("BYOC_CLOUD_REFUSED", {}, "credentials", ""),
    ("CONFIG_NOT_ALLOWED", {"reason": "edge_unsupported", "url": "https://studio.test/billing"},
     "Upgrade the plan in Kirak Studio (https://studio.test/billing)", ""),
    ("SERVER_GONE", {"url": "https://studio.test/i/1"}, "instance's page in Kirak Studio (https://studio.test/i/1)", ""),
    ("SERVER_UNREACHABLE", {}, "instance's page", ""),
    ("NOT_ALLOWED", {}, "developer access", ""),
    ("STUDIO_ERROR", {}, "Run `kirak deploy` again later", "kirak deploy"),
    ("UNSUPPORTED_KIRAK_VERSION", {}, "pip install kirak==X", ""),
    ("VALIDATION_FAILED", {}, "kirak validate", "kirak validate"),
])
def test_each_known_refusal_keeps_its_code_and_says_what_to_do(code, extra, says,
                                                                                      next_command):
    from kirak.cli.deploy.errors import refusal

    problem = refusal(code, "Studio's text", extra)
    assert (problem.code, problem.message) == (code, "Studio's text")
    assert says in problem.hint and problem.next == next_command


# Studio's messages, as Studio sends them
@pytest.mark.parametrize("code, message, extra, hint", [
    ("MOVE_IN_PROGRESS", "This app is moving: deploy it again after the move finishes", {},
     "A move can take some minutes; the instance's page in Kirak Studio shows it."),
    ("MOVE_IN_PROGRESS", "This app is moving: deploy it again after the move finishes",
     {"url": "https://studio.test/i/1"},
     "A move can take some minutes; the instance's page in Kirak Studio (https://studio.test/i/1) shows it."),
    ("CONFIG_NOT_ALLOWED", "An Edge instance cannot run this project: module x is not available. Change that in "
                           "the project, or deploy on a paid plan.",
     {"reason": "edge_unsupported", "url": "https://studio.test/billing"},
     "Upgrade the plan in Kirak Studio (https://studio.test/billing), then run `kirak deploy` again."),
])
def test_the_hint_does_not_repeat_studios_message(code, message, extra, hint):
    from kirak.cli.deploy.errors import refusal

    problem = refusal(code, message, extra)
    assert problem.hint == hint
    assert "move finishes" not in problem.hint and "Change that in the project" not in problem.hint


def test_the_block_prints_cause_hint_next_and_code():
    import io

    from rich.console import Console

    from kirak.cli import output
    from kirak.cli.deploy.errors import preview_not_claimed

    stream = io.StringIO()
    Console(file=stream, width=10_000, color_system=None).print(output.problems_view([preview_not_claimed(CLAIM_URL)]))
    lines = [line.rstrip() for line in stream.getvalue().splitlines()]
    assert lines[0].startswith("error  This folder's preview is not claimed")
    assert lines[1].startswith(f"       Claim it at {CLAIM_URL}")
    assert lines[2:] == ["       next: kirak deploy claim-code", "       Code: PREVIEW_NOT_CLAIMED"]


STUDIO_DEVELOPER_CAUSES = [
    "UPLOAD_FAILED", "UPLOAD_INVALID", "SMOKE_FAILED", "START_FAILED", "KEYS_INVALID", "DEPENDENCIES_FAILED",
    "MIGRATION_REFUSED", "MIGRATION_FAILED", "MIGRATION_CONFLICT", "DATA_LOSS_NOT_CONFIRMED",
    "BYOC_CREDENTIALS_MISSING", "BYOC_CLOUD_REFUSED", "INSTANCE_LIMIT", "WALLET_SHORT",
]
KIRAK_SIDE = "Kirak's side"


@pytest.mark.parametrize("reason", STUDIO_DEVELOPER_CAUSES)
def test_a_cause_studio_counts_as_the_developers_is_never_called_kiraks(reason):
    """Studio's DEVELOPER_CAUSES: a project or account cause, which Studio's message names."""
    from kirak.cli.deploy.errors import Context, refusal

    problem = refusal("DEPLOY_FAILED", "Version 4 is saved but did not go live", {"reason": reason,
                                                                                    "saved_version": "4"},
                      Context(job_id="j1"))
    assert KIRAK_SIDE not in problem.hint and problem.hint


@pytest.mark.parametrize("reason, next_command", [
    ("MIGRATION_FAILED", "kirak db status --deployed"), ("MIGRATION_CONFLICT", "kirak db status --deployed"),
    ("KEYS_INVALID", "kirak env"), ("DEPENDENCIES_FAILED", ""),
])
def test_a_developer_cause_says_studios_message_names_it(reason, next_command):
    from kirak.cli.deploy.errors import Context, refusal

    problem = refusal("DEPLOY_FAILED", "did not go live", {"reason": reason}, Context(job_id="j1"))
    assert "names the cause" in problem.hint and problem.next == next_command


def test_a_refused_upload_does_not_blame_the_project_alone():
    """Edge refuses a broken app and a broken Kirak runtime alike: the hint has a way on for both."""
    from kirak.cli.deploy.errors import Context, refusal

    problem = refusal("DEPLOY_FAILED", "did not go live", {"reason": "UPLOAD_FAILED"}, Context(job_id="j1"))
    assert "names the cause" not in problem.hint
    assert "your code or kirak.json" in problem.hint and "may be Kirak's" in problem.hint


def test_a_reason_studio_does_not_count_as_the_developers_is_kiraks():
    from kirak.cli.deploy.errors import Context, refusal

    problem = refusal("DEPLOY_FAILED", "did not go live", {"reason": "SOMETHING_INTERNAL", "saved_version": "4"},
                      Context(job_id="j1"))
    assert KIRAK_SIDE in problem.hint and "Version 4 is saved" in problem.hint

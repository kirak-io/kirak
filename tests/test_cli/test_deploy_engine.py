# SPDX-License-Identifier: Apache-2.0
"""Tests for execute_deploy's K1JobError handling in engine.py."""
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from kirak.cli.deploy.client import ClaimTokenAuth, DeployJobResponse, DeployResult, K1Error, K1JobError, PushedSecrets, _parse_202
from kirak.cli.deploy import placement
from kirak.cli.deploy.engine import execute_deploy, render_deploy_result
from tests.test_cli.project_files import PRODUCTION, instance_list, studio_text

# A project that deployed: Studio's project.json, as load_project_state reads it
DEPLOYED_P1 = {"project_id": "p1", "instances": {PRODUCTION: {"name": "production", "type": "essential"}}}


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text('{"name": "test"}')
    return root


def _fake_job() -> DeployJobResponse:
    return DeployJobResponse(
        job_id="j1", version_id="", status_url="", project_id="p1", project_json=studio_text("p1"),
    )


def _fake_result() -> DeployResult:
    return DeployResult(project_id="p1", version_id="2", url="https://example.kirak.dev")


def _base_patches(bundle_path: Path) -> dict:
    return {
        "kirak.cli.deploy.engine.run_preflight": AsyncMock(return_value=[]),
        "kirak.cli.deploy.state.load_project_state": MagicMock(return_value=None),
        "kirak.cli.deploy.state.load_deploy_state": MagicMock(return_value={}),
        "kirak.cli.auth.token_store.get_token": MagicMock(return_value=None),
        "kirak.cli.deploy.git.get_git_metadata": MagicMock(return_value=None),
        "kirak.cli.deploy.bundler.build_bundle": MagicMock(return_value=(bundle_path, {}, [])),
        "kirak.cli.deploy.bundler.discard_bundle": MagicMock(),
        "kirak.cli.deploy.client.upload_deploy": AsyncMock(return_value=_fake_job()),
        "kirak.cli.deploy.env_push.collect_push_variables": MagicMock(return_value=({}, None)),
        "kirak.cli.deploy.state.ensure_gitignored": MagicMock(),
        "kirak.cli.deploy.client.fetch_instances": AsyncMock(return_value=instance_list("p1")),
        "kirak.cli.deploy.state.save_deploy_state": MagicMock(),
    }


@pytest.mark.asyncio
async def test_server_problems_replace_generic_error(tmp_path):
    """When the server returns a problems list in K1JobError, those are surfaced."""
    root = _project(tmp_path)
    bundle = tmp_path / "b.tar.gz"
    bundle.write_bytes(b"x")

    server_problems = [
        {"severity": "error", "code": "missing_field", "message": "required field missing", "file": "models.json", "path": "users.type"},
        {"severity": "warning", "code": "extra_index", "message": "unused index", "file": "models.json", "path": ""},
    ]
    patches = _base_patches(bundle)
    patches["kirak.cli.deploy.client.track_progress"] = AsyncMock(
        side_effect=K1JobError("VALIDATION_FAILED", "kirak validate found problems", problems=server_problems)
    )

    with ExitStack() as stack:
        for target, mock in patches.items():
            stack.enter_context(patch(target, mock))
        data, problems = await execute_deploy(root)

    assert data is None
    codes = [p.code for p in problems]
    assert "missing_field" in codes
    assert "extra_index" in codes
    # One VALIDATION_FAILED block counts the errors, before them
    assert codes[0] == "VALIDATION_FAILED" and codes.count("VALIDATION_FAILED") == 1
    assert problems[0].message == "Your project has 1 problem to fix before it can be deployed."

    by_code = {p.code: p for p in problems}
    assert by_code["missing_field"].severity == "error"
    assert by_code["missing_field"].file == "models.json"
    assert by_code["extra_index"].severity == "warning"


@pytest.mark.asyncio
async def test_generic_error_shown_when_no_server_problems(tmp_path):
    """When K1JobError has no problems list, the generic error is shown."""
    root = _project(tmp_path)
    bundle = tmp_path / "b.tar.gz"
    bundle.write_bytes(b"x")

    patches = _base_patches(bundle)
    patches["kirak.cli.deploy.client.track_progress"] = AsyncMock(
        side_effect=K1JobError("INTAKE_FAILED", "worker crash")
    )

    with ExitStack() as stack:
        for target, mock in patches.items():
            stack.enter_context(patch(target, mock))
        data, problems = await execute_deploy(root)

    assert data is None
    assert len(problems) == 1
    assert problems[0].code == "INTAKE_FAILED"
    assert problems[0].message == "worker crash"


@pytest.mark.asyncio
async def test_a_failed_app_returns_its_log_lines(tmp_path):
    root = _project(tmp_path)
    bundle = tmp_path / "b.tar.gz"
    bundle.write_bytes(b"x")
    logs = [{"timestamp": "t", "level": "ERROR", "message": "ModuleNotFoundError: No module named 'pandas'"}]

    patches = _base_patches(bundle)
    patches["kirak.cli.deploy.client.track_progress"] = AsyncMock(side_effect=K1JobError(
        "DEPLOY_FAILED", "Version 2 is saved but did not go live", reason="START_FAILED", logs=logs))

    with ExitStack() as stack:
        for target, mock in patches.items():
            stack.enter_context(patch(target, mock))
        data, problems = await execute_deploy(root)

    assert data == {"logs": logs}
    assert problems[0].code == "DEPLOY_FAILED" and "START_FAILED" in problems[0].message


@pytest.mark.asyncio
async def test_unclaimed_project_redeploys_with_its_claim_token(tmp_path):
    """Without a bearer token, a redeploy of an unclaimed project authenticates with its stored
    claim token; Studio decides whether the project is still unclaimed and within its TTL."""
    root = _project(tmp_path)
    bundle = tmp_path / "b.tar.gz"
    bundle.write_bytes(b"x")

    patches = _base_patches(bundle)
    patches["kirak.cli.deploy.state.load_deploy_state"] = MagicMock(
        return_value={"claim_token": "ct-abc", "claim_code": "ABCD-1234", "parent_version": "1"}
    )
    patches["kirak.cli.deploy.client.track_progress"] = AsyncMock(return_value=_fake_result())

    with ExitStack() as stack:
        for target, mock in patches.items():
            stack.enter_context(patch(target, mock))
        data, problems = await execute_deploy(root)

    assert data is not None
    assert not problems
    upload = patches["kirak.cli.deploy.client.upload_deploy"]
    assert upload.call_args.args[3] == ClaimTokenAuth("ct-abc")


@pytest.mark.asyncio
async def test_a_claimed_project_drops_all_its_claim_state(tmp_path):
    """Once Studio says the project was claimed, its claim code is dead too: `kirak deploy
    claim-code` must not print it."""
    root = _project(tmp_path)
    bundle = tmp_path / "b.tar.gz"
    bundle.write_bytes(b"x")

    patches = _base_patches(bundle)
    patches["kirak.cli.deploy.state.load_deploy_state"] = MagicMock(return_value={
        "claim_token": "ct-abc", "claim_url": "https://studio/claim/1", "claim_code": "ABCD-1234", "parent_version": "1"})
    patches["kirak.cli.deploy.client.upload_deploy"] = AsyncMock(side_effect=K1Error("NOT_LOGGED_IN", "claimed"))

    with ExitStack() as stack:
        for target, mock in patches.items():
            stack.enter_context(patch(target, mock))
        data, problems = await execute_deploy(root)

    assert data is None and problems[0].code == "NOT_LOGGED_IN"
    _, saved = patches["kirak.cli.deploy.state.save_deploy_state"].call_args.args
    assert saved == {"parent_version": "1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides", [
    # What the refusal above leaves behind, and a clone of a project that was deployed with a login
    {"kirak.cli.deploy.state.load_deploy_state": MagicMock(
        return_value={"preview_project_id": "p1", "parent_version": "1"})},
    {"kirak.cli.deploy.state.load_project_state": MagicMock(return_value=DEPLOYED_P1)},
])
async def test_a_project_without_a_claim_token_needs_a_login(tmp_path, overrides):
    """Only a first deploy sends a claim code: Studio refuses one for a project it has (BAD_REQUEST)."""
    data, problems, mocks = await _deploy_with(tmp_path, overrides)

    assert data is None and [p.code for p in problems] == ["NOT_LOGGED_IN"]
    assert "project p1" in problems[0].message and problems[0].next == "kirak login --no-wait"
    mocks["upload_deploy"].assert_not_called()
    # A logged-in deploy still needs the project's id
    mocks["save_deploy_state"].assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("state, token, refusal", [
    ({"claim_token": "ct-abc", "preview_project_id": "p1"}, None,
     K1Error("NOT_LOGGED_IN", "This preview has been claimed: log in to deploy it", reason="claimed")),
    ({}, "tok", K1Error("SESSION_EXPIRED", "Session expired")),
])
async def test_a_redeploy_refused_at_its_secrets_push_reports_only_the_upload_s_error(tmp_path, state, token, refusal):
    """A redeploy pushes its secrets before the upload. A refused login or claim token there is refused again by the
    upload, whose error says what to do: the push adds no warning that the deploy went on."""
    overrides = {
        "kirak.cli.auth.token_store.get_token": MagicMock(return_value=token),
        "kirak.cli.deploy.state.load_deploy_state": MagicMock(return_value={"parent_version": "1", **state}),
        "kirak.cli.deploy.env_push.collect_push_variables": MagicMock(return_value=({"A_KEY": "v"}, [])),
        "kirak.cli.deploy.client.push_env": AsyncMock(side_effect=refusal),
        "kirak.cli.deploy.client.upload_deploy": AsyncMock(side_effect=refusal),
    }
    if token:
        overrides["kirak.cli.deploy.state.load_project_state"] = MagicMock(return_value=ALREADY_DEPLOYED)

    data, problems, mocks = await _deploy_with(tmp_path, overrides)

    mocks["push_env"].assert_awaited()
    assert data is None and [p.code for p in problems] == [refusal.code]


@pytest.mark.asyncio
async def test_a_refused_claim_token_is_not_reported_as_a_claim(tmp_path):
    """Studio refuses a claim token alike when the project was claimed and when the token is
    another project's (a copied project folder), so the message must not say it was claimed."""
    root = _project(tmp_path)
    bundle = tmp_path / "b.tar.gz"
    bundle.write_bytes(b"x")

    patches = _base_patches(bundle)
    patches["kirak.cli.deploy.state.load_deploy_state"] = MagicMock(return_value={
        "claim_token": "ct-other", "parent_version": "1"})
    patches["kirak.cli.deploy.client.upload_deploy"] = AsyncMock(
        side_effect=K1Error("NOT_LOGGED_IN", "The claim token is not valid for this project"))

    with ExitStack() as stack:
        for target, mock in patches.items():
            stack.enter_context(patch(target, mock))
        data, problems = await execute_deploy(root)

    assert data is None and problems[0].code == "NOT_LOGGED_IN"
    message = problems[0].message
    assert "has been claimed" not in message
    assert "not valid for this project" in message
    assert "another project" in message and "Log in" in problems[0].hint
    assert problems[0].next == "kirak login --no-wait"


@pytest.mark.asyncio
async def test_a_deploy_stopped_after_studio_saved_it_keeps_the_version(tmp_path):
    """Ctrl+C after the job saved version 14: the next bundle must be built on 14, not on 13."""
    root = _project(tmp_path)
    bundle = tmp_path / "b.tar.gz"
    bundle.write_bytes(b"x")

    async def saved_then_stopped(*_args, on_version, **_named):
        on_version("14")
        raise KeyboardInterrupt

    patches = _base_patches(bundle)
    patches["kirak.cli.deploy.state.load_project_state"] = MagicMock(return_value=DEPLOYED_P1)
    patches["kirak.cli.deploy.state.load_deploy_state"] = MagicMock(return_value={"parent_version": "13"})
    patches["kirak.cli.deploy.client.track_progress"] = AsyncMock(side_effect=saved_then_stopped)
    # An account's project (project.json) deploys only with a login
    patches["kirak.cli.auth.token_store.get_token"] = MagicMock(return_value="tok")

    with ExitStack() as stack:
        for target, mock in patches.items():
            stack.enter_context(patch(target, mock))
        with pytest.raises(KeyboardInterrupt):
            await execute_deploy(root)

    _, saved = patches["kirak.cli.deploy.state.save_deploy_state"].call_args.args
    assert saved["parent_version"] == "14"


@pytest.mark.asyncio
async def test_a_successful_deploy_returns_studio_s_warnings(tmp_path):
    from kirak.core.problems import warning

    root = _project(tmp_path)
    bundle = tmp_path / "b.tar.gz"
    bundle.write_bytes(b"x")
    result = _fake_result()
    result.warnings = [warning("FREE_TIER_NO_TRANSACTIONS", "D1 has no transactions: hooks/orders.py:2")]

    patches = _base_patches(bundle)
    patches["kirak.cli.deploy.client.track_progress"] = AsyncMock(return_value=result)

    with ExitStack() as stack:
        for target, mock in patches.items():
            stack.enter_context(patch(target, mock))
        data, problems = await execute_deploy(root)

    assert data is not None
    assert [(p.severity, p.code) for p in problems] == [("warning", "FREE_TIER_NO_TRANSACTIONS")]


@pytest.mark.asyncio
async def test_bearer_token_bypasses_unclaimed_block(tmp_path):
    """A user with a bearer token can redeploy even if claim_token is in state."""
    root = _project(tmp_path)
    bundle = tmp_path / "b.tar.gz"
    bundle.write_bytes(b"x")

    patches = _base_patches(bundle)
    patches["kirak.cli.auth.token_store.get_token"] = MagicMock(return_value="tok-xyz")
    patches["kirak.cli.deploy.state.load_project_state"] = MagicMock(return_value=DEPLOYED_P1)
    patches["kirak.cli.deploy.state.load_deploy_state"] = MagicMock(
        return_value={"claim_token": "ct-abc", "claim_code": "ABCD-1234", "parent_version": "1"}
    )
    patches["kirak.cli.deploy.client.track_progress"] = AsyncMock(return_value=_fake_result())

    with ExitStack() as stack:
        for target, mock in patches.items():
            stack.enter_context(patch(target, mock))
        data, problems = await execute_deploy(root)

    assert data is not None
    assert not any(p.code == "UNCLAIMED_PROJECT" for p in problems)
    # The account owns the project now, so the claim state is dropped
    _, saved = patches["kirak.cli.deploy.state.save_deploy_state"].call_args.args
    assert saved == {"parent_version": "2"}


@pytest.mark.asyncio
async def test_generic_error_shown_when_server_problems_empty(tmp_path):
    """When K1JobError has an empty problems list, the generic error is shown."""
    root = _project(tmp_path)
    bundle = tmp_path / "b.tar.gz"
    bundle.write_bytes(b"x")

    patches = _base_patches(bundle)
    patches["kirak.cli.deploy.client.track_progress"] = AsyncMock(
        side_effect=K1JobError("REJECTED", "deploy rejected", problems=[])
    )

    with ExitStack() as stack:
        for target, mock in patches.items():
            stack.enter_context(patch(target, mock))
        data, problems = await execute_deploy(root)

    assert data is None
    assert len(problems) == 1
    assert problems[0].code == "REJECTED"


async def _refused(tmp_path, error, patches=None):
    root = _project(tmp_path)
    bundle = tmp_path / "b.tar.gz"
    bundle.write_bytes(b"x")
    patches = {**_base_patches(bundle), **(patches or {})}
    patches["kirak.cli.deploy.client.track_progress"] = AsyncMock(side_effect=error)
    with ExitStack() as stack:
        for target, mock in patches.items():
            stack.enter_context(patch(target, mock))
        return await execute_deploy(root)


@pytest.mark.asyncio
async def test_problems_given_as_text_are_shown(tmp_path):
    problem = "customers.phone: 'type' changed from 'string' to 'integer'"
    _, problems = await _refused(tmp_path, K1JobError("MIGRATION_REFUSED", "cannot be applied", problems=[problem]))
    assert [(p.code, p.message) for p in problems] == [("MIGRATION_REFUSED", problem)]


@pytest.mark.asyncio
async def test_each_drop_is_shown_with_how_to_accept_it(tmp_path):
    error = K1JobError("DATA_LOSS_BLOCKED", "This is a destructive migration", drops=["column customers.phone"])
    _, problems = await _refused(tmp_path, error)
    [problem] = problems
    assert problem.code == "DATA_LOSS_BLOCKED"
    assert "column customers.phone" in problem.message and "--allow-data-loss" in problem.message


async def _run_job(tmp_path, side_effects, **kwargs):
    root = _project(tmp_path)
    bundle = tmp_path / "b.tar.gz"
    bundle.write_bytes(b"x")
    patches = _base_patches(bundle)
    patches["kirak.cli.deploy.client.track_progress"] = AsyncMock(side_effect=side_effects)
    with ExitStack() as stack:
        for target, mock in patches.items():
            stack.enter_context(patch(target, mock))
        result = await execute_deploy(root, **kwargs)
    return result, patches["kirak.cli.deploy.client.upload_deploy"]


_DATA_LOSS = K1JobError("DATA_LOSS_BLOCKED", "This is a destructive migration",
                        drops=["column customers.phone"])


@pytest.mark.asyncio
async def test_confirmed_data_loss_retries_the_deploy_allowing_it(tmp_path):
    confirm = MagicMock(return_value=True)
    (data, problems), upload = await _run_job(
        tmp_path, [_DATA_LOSS, _fake_result()], prompter=MagicMock(confirm_data_loss=confirm),
    )
    confirm.assert_called_once_with(["column customers.phone"])
    assert data is not None
    assert not problems
    assert [c.kwargs["allow_data_loss"] for c in upload.call_args_list] == [False, True]


@pytest.mark.asyncio
async def test_declined_data_loss_is_cancelled_without_retry(tmp_path):
    """The question defaults to Cancel, and a "no" is the user's cancel."""
    confirm = MagicMock(return_value=False)
    (data, problems), upload = await _run_job(tmp_path, [_DATA_LOSS], prompter=MagicMock(confirm_data_loss=confirm))
    confirm.assert_called_once_with(["column customers.phone"])
    assert data is None
    assert upload.call_count == 1
    assert [p.code for p in problems] == ["CANCELLED"]


@pytest.mark.asyncio
async def test_data_loss_is_refused_when_no_one_can_confirm(tmp_path):
    """The MCP tool and a script pass no confirmer, so a drop is refused, with the choice in data.needs."""
    (data, problems), upload = await _run_job(tmp_path, [_DATA_LOSS])
    assert data["needs"]["code"] == "DATA_LOSS_BLOCKED"
    assert upload.call_count == 1
    assert "--allow-data-loss" in problems[0].message


@pytest.mark.asyncio
async def test_data_loss_is_not_asked_again_when_already_allowed(tmp_path):
    confirm = MagicMock(return_value=True)
    (data, problems), upload = await _run_job(
        tmp_path, [_DATA_LOSS], allow_data_loss=True, prompter=MagicMock(confirm_data_loss=confirm),
    )
    confirm.assert_not_called()
    assert data is None
    assert upload.call_count == 1
    assert problems[0].code == "DATA_LOSS_BLOCKED"


@pytest.mark.asyncio
async def test_a_refusal_after_the_confirmed_retry_stops_the_deploy(tmp_path):
    confirm = MagicMock(return_value=True)
    (data, problems), upload = await _run_job(
        tmp_path, [_DATA_LOSS, _DATA_LOSS], prompter=MagicMock(confirm_data_loss=confirm),
    )
    confirm.assert_called_once()
    assert data is None
    assert upload.call_count == 2
    assert problems[0].code == "DATA_LOSS_BLOCKED"


@pytest.mark.asyncio
async def test_the_reason_is_part_of_the_message(tmp_path):
    error = K1JobError("DEPLOY_FAILED", "Version 3 is saved but did not go live", reason="SMOKE_FAILED")
    _, problems = await _refused(tmp_path, error)
    assert problems[0].message == "Version 3 is saved but did not go live (SMOKE_FAILED)"


@pytest.mark.asyncio
async def test_a_refused_first_deploy_keeps_the_project_for_the_retry(tmp_path):
    """A preview (no login) has no project.json: its project id is kept in deploy.json for the rerun."""
    saved = MagicMock()
    await _refused(tmp_path, K1JobError("VALIDATION_FAILED", "kirak validate found problems"),
                   {"kirak.cli.deploy.state.save_deploy_state": saved})
    [(_, state), ] = [c.args for c in saved.call_args_list]
    assert state["preview_project_id"] == "p1"


@pytest.mark.asyncio
async def test_failed_deploy_persists_saved_version_for_retry(tmp_path):
    """When a job fails but Studio saved a version, parent_version is persisted so the
    next deploy sends the correct ancestor and avoids a false DEPLOY_AHEAD 409."""
    save_deploy = MagicMock()
    _, problems = await _refused(
        tmp_path,
        K1JobError("ImageBuildError", "image build failed", saved_version="7"),
        {"kirak.cli.deploy.state.save_deploy_state": save_deploy},
    )
    assert problems[0].code == "ImageBuildError"
    # save_deploy_state is called once before tracking (after upload) and once on failure
    assert save_deploy.call_count == 2
    _, state = save_deploy.call_args.args
    assert state["parent_version"] == "7"


@pytest.mark.asyncio
async def test_failed_deploy_without_saved_version_does_not_persist(tmp_path):
    """When a job fails with no saved_version, parent_version is NOT written."""
    save_deploy = MagicMock()
    _, problems = await _refused(
        tmp_path,
        K1JobError("START_FAILED", "worker never started"),
        {"kirak.cli.deploy.state.save_deploy_state": save_deploy},
    )
    assert problems[0].code == "START_FAILED"
    # Only the pre-tracking save; no extra save on failure
    assert save_deploy.call_count == 1


def test_the_202_response_carries_the_custom_python_count():
    job = _parse_202({"data": {"job_id": 7, "project_id": 3, "restricted": "custom_python_blocked", "python_files": 2}})
    assert job.restricted == "custom_python_blocked" and job.python_files == 2


def test_a_202_without_custom_python_has_no_restriction():
    job = _parse_202({"data": {"job_id": 7, "project_id": 3}})
    assert job.restricted is None and job.python_files == 0


@pytest.mark.asyncio
async def test_custom_python_from_the_deploy_response_reaches_the_result(tmp_path):
    root = _project(tmp_path)
    bundle = tmp_path / "b.tar.gz"
    bundle.write_bytes(b"x")
    job = _fake_job()
    job.restricted = "custom_python_blocked"
    job.python_files = 2

    patches = _base_patches(bundle)
    patches["kirak.cli.deploy.client.upload_deploy"] = AsyncMock(return_value=job)
    patches["kirak.cli.deploy.client.track_progress"] = AsyncMock(return_value=_fake_result())

    with ExitStack() as stack:
        for target, mock in patches.items():
            stack.enter_context(patch(target, mock))
        data, _ = await execute_deploy(root)

    assert data["restricted"] == "custom_python_blocked"
    assert data["python_files"] == 2


def _rows(result: DeployResult) -> list:
    return [text for _label, text, _style in render_deploy_result(result, []).rows]


def test_the_text_says_what_the_unclaimed_instance_does_not_run():
    result = DeployResult(project_id="p1", version_id="2", url="https://x.kirak.dev",
                          claim_url="https://studio.kirak.io/claim/abc",
                          restricted="custom_python_blocked", python_files=1)
    assert _rows(result)[-1] == ("Until then, custom endpoints answer 403 INSTANCE_NOT_CLAIMED, and hooks, tools and "
                                 "tasks don't run.")


def test_the_result_lists_what_the_deploy_was_told_to_drop():
    from kirak.cli.deploy.engine import build_deploy_envelope

    result = DeployResult(project_id="p1", version_id="2", url="https://x.kirak.dev",
                          accepted_data_loss=["column posts.summary", "table drafts"])

    assert build_deploy_envelope(result, [])["accepted_data_loss"] == ["column posts.summary", "table drafts"]
    assert _rows(result)[-1] == "Data deleted   column posts.summary, table drafts"


def test_a_deploy_that_dropped_nothing_has_no_data_loss_key_or_line():
    from kirak.cli.deploy.engine import build_deploy_envelope

    assert "accepted_data_loss" not in build_deploy_envelope(_fake_result(), [])
    assert not any("Data deleted" in text for text in _rows(_fake_result()))


def test_no_custom_python_means_no_note():
    assert not any("Custom Python" in text for text in _rows(_fake_result()))


async def test_preflight_leaves_out_the_auth_keys_the_deploy_service_sets(tmp_path, monkeypatch):
    """The deployed app gets its auth keys from the deploy service, not the local .env;
    a declared provider secret missing locally is still reported: it is pushed from the .env."""
    from kirak.cli.deploy.engine import run_preflight

    monkeypatch.setenv("KIRAK_SKIP_VERSION_CHECK", "1")
    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text(
        '{"modules": ["notifications"], "notifications": {"email": {"default_provider": "resend",'
        ' "providers": {"resend": {"type": "resend"}}}}}', encoding="utf-8")
    missing = [p.message.split()[0] for p in await run_preflight(root, None) if p.code == "env_missing"]
    assert missing == ["KIRAK_NOTIFICATION_EMAIL_RESEND_API_KEY"]


@pytest.mark.asyncio
async def test_preflight_warns_when_deploy_json_is_tracked_in_git(tmp_path, monkeypatch):
    """DPL-B8: .kirak/deploy.json holds the claim token; committed, it reaches everyone with the repo.
    The git check itself is tested in test_deploy_state.py."""
    from kirak.cli.deploy.engine import run_preflight

    monkeypatch.setenv("KIRAK_SKIP_VERSION_CHECK", "1")
    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text("{}", encoding="utf-8")
    with patch("subprocess.run") as git:
        git.return_value.returncode = 1
        assert all(p.code != "DEPLOY_JSON_TRACKED" for p in await run_preflight(root, None))
        git.return_value.returncode = 0
        tracked = [p for p in await run_preflight(root, None) if p.code == "DEPLOY_JSON_TRACKED"]
    assert len(tracked) == 1 and tracked[0].severity == "warning"
    assert "git rm --cached .kirak/deploy.json" in tracked[0].message


OPTIONS = {
    "targets": [{"target": "edge", "available": True, "cost": "free", "price": None, "reason": None}],
    "dedicated": {"target": "dedicated", "location": "nbg1", "sizes": [
        {"size": "cx23", "name": "Small", "cores": 2, "memory_gb": 4, "disk_gb": 40, "price": "4.50"}]},
}
ALREADY_DEPLOYED = DEPLOYED_P1


async def _deploy(tmp_path, token="tok", project_state=None, fetch=None, track=None, **kwargs):
    """execute_deploy with the network faked; returns (data, problems, the mocks by name)."""
    root = _project(tmp_path)
    bundle = tmp_path / "b.tar.gz"
    bundle.write_bytes(b"x")
    patches = _base_patches(bundle)
    patches["kirak.cli.auth.token_store.get_token"] = MagicMock(return_value=token)
    patches["kirak.cli.deploy.state.load_project_state"] = MagicMock(return_value=project_state)
    patches["kirak.cli.deploy.client.fetch_options"] = fetch or AsyncMock(return_value=OPTIONS)
    patches["kirak.cli.deploy.client.track_progress"] = track or AsyncMock(return_value=_fake_result())
    with ExitStack() as stack:
        for name, mock in patches.items():
            stack.enter_context(patch(name, mock))
        data, problems = await execute_deploy(root, **kwargs)
    return data, problems, {name.rsplit(".", 1)[1]: mock for name, mock in patches.items()}


@pytest.mark.asyncio
async def test_a_fresh_clone_with_the_live_commit_deploys(tmp_path):
    """It has no deploy.json, so it names no parent version and Studio first answers DEPLOY_AHEAD."""
    from kirak.cli.deploy.client import K1Error

    bundle = tmp_path / "b.tar.gz"
    bundle.write_bytes(b"x")
    patches = _base_patches(bundle)
    accepted = patches["kirak.cli.deploy.client.upload_deploy"].return_value
    upload = AsyncMock(side_effect=[K1Error("DEPLOY_AHEAD", "newer", commit_sha="a" * 40), accepted])
    patches["kirak.cli.deploy.client.upload_deploy"] = upload
    patches["kirak.cli.auth.token_store.get_token"] = MagicMock(return_value="tok")
    patches["kirak.cli.deploy.state.load_project_state"] = MagicMock(return_value=DEPLOYED_P1)
    patches["kirak.cli.deploy.client.track_progress"] = AsyncMock(return_value=_fake_result())
    patches["kirak.cli.deploy.conflict._is_ancestor"] = MagicMock(return_value=True)
    with ExitStack() as stack:
        for name, mock in patches.items():
            stack.enter_context(patch(name, mock))
        data, problems = await execute_deploy(_project(tmp_path))
    assert data is not None and problems == []
    assert upload.await_args.kwargs["ancestor_proof"] == "a" * 40


@pytest.mark.asyncio
class TestWhereAFirstDeployRuns:
    @pytest.mark.parametrize("prompter", [None, MagicMock()])
    async def test_without_a_type_none_is_sent_and_nothing_is_asked(self, tmp_path, prompter):
        """Studio takes the plan's one included type, or keeps the upload as a draft for the user to choose."""
        data, problems, mocks = await _deploy(tmp_path, prompter=prompter)

        assert data is not None and problems == []
        assert mocks["upload_deploy"].await_args.kwargs.keys() == {
            "allow_data_loss", "discard_studio_changes", "accepts_draft", "_client"}
        mocks["fetch_options"].assert_not_awaited()
        assert prompter is None or prompter.mock_calls == []

    @pytest.mark.parametrize("flags", [("dedicated", "Large"), ("dedicated", "cx33"), ("elastic", None)])
    async def test_a_type_that_may_be_bought_is_sent_as_named(self, tmp_path, flags):
        """Studio matches the size and says what must be bought: the CLI neither checks nor buys."""
        data, problems, mocks = await _deploy(tmp_path, instance_type=flags[0], size=flags[1])

        assert data is not None and problems == []
        sent = mocks["upload_deploy"].await_args.kwargs
        assert (sent["host"], sent["size"], sent["accepts_draft"]) == (*flags, True)
        mocks["fetch_options"].assert_not_awaited()

    @pytest.mark.parametrize("target", ["edge", "essential", "elastic"])
    async def test_each_type_is_sent_as_its_studio_target(self, tmp_path, target):
        """On a plan with Edge and a Cloud Run type, --type edge reaches Edge."""
        options = {"targets": [{"target": name, "available": True, "cost": "included", "price": None, "reason": None}
                               for name in ("edge", "essential", "elastic")]}
        data, problems, mocks = await _deploy(tmp_path, instance_type=target, fetch=AsyncMock(return_value=options))

        assert data is not None and problems == []
        assert mocks["upload_deploy"].await_args.kwargs["host"] == target

    async def test_a_project_that_already_deployed_keeps_its_host_and_is_not_asked(self, tmp_path):
        data, problems, mocks = await _deploy(tmp_path, project_state=ALREADY_DEPLOYED)

        assert data is not None and problems == []
        mocks["fetch_options"].assert_not_awaited()
        assert "host" not in mocks["upload_deploy"].await_args.kwargs

    @pytest.mark.parametrize("flags", [{"instance_type": "dedicated", "size": "cx23"}, {"instance_type": "elastic"},
                                       {"instance_type": "own-cloud", "cloud": "aws", "region": "eu-west-1"}])
    async def test_a_redeploy_with_placement_flags_keeps_its_instance_and_says_they_were_ignored(self, tmp_path, flags):
        """The flags are not sent, so a redeploy never makes or buys another instance."""
        data, problems, mocks = await _deploy(tmp_path, project_state=ALREADY_DEPLOYED, **flags)

        assert data is not None
        assert [(p.code, p.severity) for p in problems] == [("PLACEMENT_IGNORED", "warning")]
        assert "--type, --size, --cloud and --region apply only to a new instance, so they were ignored" in problems[0].message
        mocks["fetch_options"].assert_not_awaited()
        assert "host" not in mocks["upload_deploy"].await_args.kwargs

    async def test_a_deploy_without_a_login_has_no_choice_and_is_not_asked(self, tmp_path):
        data, problems, mocks = await _deploy(tmp_path, token=None)

        assert data is not None and problems == []
        mocks["fetch_options"].assert_not_awaited()
        assert "host" not in mocks["upload_deploy"].await_args.kwargs

    async def test_naming_a_host_without_a_login_is_refused(self, tmp_path):
        data, problems, mocks = await _deploy(tmp_path, token=None, instance_type="edge")

        assert data is None and [p.code for p in problems] == ["NOT_LOGGED_IN"]
        mocks["upload_deploy"].assert_not_awaited()

    async def test_a_host_the_service_does_not_know_is_refused_before_anything_runs(self, tmp_path):
        data, problems, mocks = await _deploy(tmp_path, instance_type="dedicated")

        assert data is None and [p.code for p in problems] == ["BAD_HOST"]
        mocks["run_preflight"].assert_not_awaited()

    async def test_a_data_loss_retry_goes_to_the_same_host(self, tmp_path):
        track = AsyncMock(side_effect=[K1JobError("DATA_LOSS_BLOCKED", "drops", drops=["users"]), _fake_result()])

        data, problems, mocks = await _deploy(tmp_path, track=track, instance_type="edge",
                                              prompter=MagicMock(confirm_data_loss=lambda drops: True))

        assert data is not None
        hosts = [call.kwargs["host"] for call in mocks["upload_deploy"].await_args_list]
        assert hosts == ["edge", "edge"]

    async def test_a_data_loss_retry_keeps_the_type_its_size_named(self, tmp_path):
        track = AsyncMock(side_effect=[K1JobError("DATA_LOSS_BLOCKED", "drops", drops=["users"]), _fake_result()])
        options = {"targets": [{"target": "elastic", "cost": "included"}, {"target": "essential", "cost": "included"}]}

        data, problems, mocks = await _deploy(tmp_path, track=track, instance_type="elastic",
                                              fetch=AsyncMock(return_value=options),
                                              prompter=MagicMock(confirm_data_loss=lambda drops: True))

        assert data is not None
        sent = [(call.kwargs["host"], call.kwargs["size"]) for call in mocks["upload_deploy"].await_args_list]
        assert sent == [("elastic", None), ("elastic", None)]


@pytest.mark.asyncio
class TestLoadOptions:
    async def test_without_a_login_it_says_to_log_in(self):
        from kirak.cli.deploy.engine import load_options

        with patch("kirak.cli.auth.token_store.get_token", MagicMock(return_value=None)):
            data, problems = await load_options()

        assert data is None and [p.code for p in problems] == ["NOT_LOGGED_IN"]

    async def test_logged_in_it_returns_what_studio_answers(self):
        from kirak.cli.deploy.engine import load_options

        with patch("kirak.cli.auth.token_store.get_token", MagicMock(return_value="tok")):
            with patch("kirak.cli.deploy.client.fetch_options", AsyncMock(return_value=OPTIONS)):
                data, problems = await load_options()

        assert data == placement.shown(OPTIONS) and problems == []


BYOC_OPTIONS = {
    **OPTIONS,
    "byoc": {"target": "byoc", "available": True, "reason": None, "clouds": [
        {"cloud": "aws", "name": "AWS EC2", "default_region": "us-east-1", "default_size": "t3.medium",
         "credentials": ["KIRAK_HOSTING_AWS_ACCESS_KEY", "KIRAK_HOSTING_AWS_SECRET_KEY"], "regions": [], "sizes": []}]},
}
@pytest.mark.asyncio
class TestTheSizesOfYourOwnCloud:
    """kirak deploy --options --cloud: the sizes the user's own account offers, read by Studio with the credentials it
    holds."""

    @staticmethod
    async def _options(root, cloud="aws", region="eu-west-1", fetch=None, **entry):
        import copy

        from kirak.cli.deploy.engine import load_options

        options = copy.deepcopy(BYOC_OPTIONS)
        options["byoc"]["clouds"][0].update(entry)
        fetch = fetch or AsyncMock(return_value=options)
        with patch("kirak.cli.auth.token_store.get_token", MagicMock(return_value="tok")), \
                patch("kirak.cli.deploy.client.fetch_options", fetch):
            data, problems = await load_options(cloud, region, root)
        return data, problems, fetch

    async def test_the_sizes_studio_read_are_listed_with_their_region(self, tmp_path):
        data, problems, fetch = await self._options(
            _project(tmp_path), sizes_region="eu-west-1", sizes=[{"size": "m7i.large", "name": "2 vCPU / 8 GB"}])

        assert problems == [] and fetch.await_args.args[1:] == ("aws", "eu-west-1", None)
        text = placement.render_options(data, "aws")
        assert "Sizes in eu-west-1" in text and "m7i.large" in text
        assert "kirak deploy --options --cloud" not in text

    async def test_the_folder_s_project_is_named_so_studio_uses_its_credentials(self, tmp_path):
        root = _project(tmp_path)
        (root / ".kirak").mkdir(exist_ok=True)
        (root / ".kirak" / "project.json").write_text(studio_text("p1"), encoding="utf-8")
        _, _, fetch = await self._options(root, sizes_region="eu-west-1")

        assert fetch.await_args.args[3] == "p1"

    async def test_when_studio_could_not_read_them_the_usual_sizes_stay_with_a_warning(self, tmp_path):
        data, problems, _ = await self._options(_project(tmp_path))

        assert data["byoc"]["clouds"][0]["cloud"] == "aws"
        assert [(p.code, p.severity) for p in problems] == [("BYOC_SIZES_FIXED", "warning")]
        assert "saved in Kirak Studio" in problems[0].message

    async def test_a_cloud_studio_does_not_know_is_its_refusal(self, tmp_path):
        """Which clouds there are is Studio's to say, not a list in the CLI."""
        refused = AsyncMock(side_effect=K1Error("BAD_REQUEST", "cloud must be one of aws, azure, gcp"))
        data, problems, _ = await self._options(_project(tmp_path), cloud="oracle", fetch=refused)

        assert data is None and [(p.code, p.message) for p in problems] == [
            ("BAD_REQUEST", "cloud must be one of aws, azure, gcp")]

    async def test_a_region_alone_is_refused(self):
        from kirak.cli.deploy.engine import load_options

        data, problems = await load_options(None, "eu-west-1")

        assert data is None and [p.code for p in problems] == ["BAD_HOST"]


@pytest.mark.asyncio
class TestAnInstanceInYourOwnCloud:
    async def test_the_flags_reach_the_upload_and_studio_is_not_asked_first(self, tmp_path):
        data, problems, mocks = await _deploy(tmp_path, instance_type="own-cloud", cloud="aws", region="eu-west-1",
                                              size="t3.small")

        assert data is not None and problems == []
        sent = mocks["upload_deploy"].await_args.kwargs
        assert (sent["host"], sent["size"], sent["cloud"], sent["region"]) == ("byoc", "t3.small", "aws", "eu-west-1")
        assert sent["accepts_draft"] is True and "hosting_credentials" not in sent
        mocks["fetch_options"].assert_not_awaited()

    async def test_a_cloud_is_needed_before_anything_runs(self, tmp_path):
        data, problems, mocks = await _deploy(tmp_path, instance_type="own-cloud")

        assert data is None and [p.code for p in problems] == ["BAD_HOST"]
        mocks["run_preflight"].assert_not_awaited()

    async def test_a_data_loss_retry_goes_to_the_same_cloud_and_region(self, tmp_path):
        track = AsyncMock(side_effect=[K1JobError("DATA_LOSS_BLOCKED", "drops", drops=["users"]), _fake_result()])
        data, problems, mocks = await _deploy(tmp_path, track=track, instance_type="own-cloud", cloud="aws",
                                              region="eu-west-1",
                                              prompter=MagicMock(confirm_data_loss=lambda drops: True))

        assert data is not None
        sent = [call.kwargs for call in mocks["upload_deploy"].await_args_list]
        assert [(s["host"], s["cloud"], s["region"]) for s in sent] == [("byoc", "aws", "eu-west-1")] * 2


async def _deploy_with(tmp_path, overrides, **kwargs):
    """execute_deploy with the network faked and `overrides` patched in; returns (data, problems, mocks by name)."""
    root = _project(tmp_path)
    bundle = tmp_path / "b.tar.gz"
    bundle.write_bytes(b"x")
    patches = {**_base_patches(bundle),
               "kirak.cli.deploy.client.track_progress": AsyncMock(return_value=_fake_result()), **overrides}
    with ExitStack() as stack:
        for name, mock in patches.items():
            stack.enter_context(patch(name, mock))
        data, problems = await execute_deploy(root, **kwargs)
    return data, problems, {name.rsplit(".", 1)[1]: mock for name, mock in patches.items()}


def _building_real_bundles(built):
    from kirak.cli.deploy.bundler import build_bundle

    def build(*args, **kwargs):
        made = build_bundle(*args, **kwargs)
        built.append(made[0])
        return made
    return MagicMock(side_effect=build)


@pytest.mark.asyncio
async def test_every_bundle_is_removed_once_its_upload_is_done(tmp_path):
    from kirak.cli.deploy.bundler import discard_bundle

    built = []
    upload = AsyncMock(side_effect=[K1Error("DEPLOY_AHEAD", "behind", current_version=3), _fake_job()])
    data, _, _ = await _deploy_with(tmp_path, {
        "kirak.cli.deploy.state.load_deploy_state": MagicMock(return_value={"claim_token": "ct"}),
        "kirak.cli.deploy.bundler.build_bundle": _building_real_bundles(built),
        "kirak.cli.deploy.bundler.discard_bundle": discard_bundle,
        "kirak.cli.deploy.client.upload_deploy": upload,
    })

    assert data is not None and len(built) == 2
    assert not any(path.parent.exists() for path in built)


@pytest.mark.asyncio
async def test_a_refused_upload_removes_its_bundle_too(tmp_path):
    from kirak.cli.deploy.bundler import discard_bundle

    built = []
    data, problems, _ = await _deploy_with(tmp_path, {
        "kirak.cli.deploy.bundler.build_bundle": _building_real_bundles(built),
        "kirak.cli.deploy.bundler.discard_bundle": discard_bundle,
        "kirak.cli.deploy.client.upload_deploy": AsyncMock(side_effect=K1Error("BUNDLE_TOO_LARGE", "too large")),
    })

    assert data is None and problems[0].code == "BUNDLE_TOO_LARGE"
    assert len(built) == 1 and not built[0].parent.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("studio_answer", ["same", "mismatch", "unknown"])
async def test_a_newer_kirak_on_pypi_is_never_a_deploy_problem(tmp_path, studio_answer):
    """Studio deploys exactly one Kirak version; a newer release is the CLI's update notice."""
    from kirak.cli.deploy import version_check
    from kirak.cli.deploy.engine import run_preflight
    from kirak.core.problems import error, warning

    studio = {
        "same": None,
        "mismatch": error("KIRAK_VERSION_MISMATCH", "Studio deploys Kirak 0.3.0"),
        "unknown": warning(version_check.STUDIO_VERSION_UNKNOWN, "Could not reach Studio"),
    }[studio_answer]
    root = _project(tmp_path)
    with patch("kirak.cli.deploy.engine.check_studio_version", AsyncMock(return_value=studio)), \
            patch("subprocess.run") as git:
        git.return_value.returncode = 1
        codes = [p.code for p in await run_preflight(root, None)]

    assert "UPDATE_AVAILABLE" not in codes


def test_secrets_studio_kept_are_one_neutral_line():
    from kirak.cli.deploy.engine import build_deploy_envelope

    result = DeployResult(project_id="p1", version_id="2", url="https://x.kirak.dev", env_vars_kept=["A_KEY", "B_KEY"])

    assert _rows(result)[-1] == (
        "Secrets already set in Studio, kept as they are there (change them in Studio): A_KEY, B_KEY")
    assert build_deploy_envelope(result, [])["env_vars_kept"] == ["A_KEY", "B_KEY"]


def test_secrets_studio_refused_are_named_with_the_reason():
    from kirak.cli.deploy.engine import build_deploy_envelope

    refused = [{"name": "BIG", "reason": "too_large", "limit_bytes": 65536}, {"name": "BLANK", "reason": "empty"}]
    result = DeployResult(project_id="p1", version_id="2", url="https://x.kirak.dev", env_vars_refused=refused)

    assert _rows(result)[-1] == "Secrets Studio did not save: BIG (over its 64 KB limit), BLANK (empty)."
    assert build_deploy_envelope(result, [])["env_vars_refused"] == refused


@pytest.mark.asyncio
async def test_a_failed_secrets_push_names_studio_s_answer(tmp_path, monkeypatch):
    monkeypatch.delenv("KIRAK_API_KEY", raising=False)
    data, problems, _ = await _deploy_with(tmp_path, {
        "kirak.cli.auth.token_store.get_token": MagicMock(return_value="tok"),
        "kirak.cli.deploy.state.load_project_state": MagicMock(return_value=ALREADY_DEPLOYED),
        "kirak.cli.deploy.env_push.collect_push_variables": MagicMock(return_value=({"A_KEY": "v"}, [])),
        "kirak.cli.deploy.client.push_env": AsyncMock(side_effect=K1Error("NOT_LOGGED_IN", "Authentication required")),
    })

    [failed] = [p for p in problems if p.code == "ENV_PUSH_FAILED"]
    assert failed.message == "Could not push the project's secrets to Studio (Authentication required)."
    assert failed.hint == "The deploy went on without them. Run `kirak env push` to push them again."


@pytest.mark.asyncio
@pytest.mark.parametrize("api_key", [None, "kk_test"])
async def test_a_project_this_account_cannot_deploy_is_named_with_the_ways_out(tmp_path, monkeypatch, api_key):
    if api_key:
        monkeypatch.setenv("KIRAK_API_KEY", api_key)
    else:
        monkeypatch.delenv("KIRAK_API_KEY", raising=False)
    not_found = K1Error("PROJECT_NOT_FOUND", "No such project")

    data, problems, mocks = await _deploy_with(tmp_path, {
        "kirak.cli.auth.token_store.get_token": MagicMock(return_value="tok"),
        "kirak.cli.deploy.state.load_project_state": MagicMock(return_value=ALREADY_DEPLOYED),
        "kirak.cli.deploy.env_push.collect_push_variables": MagicMock(return_value=({"A_KEY": "v"}, [])),
        "kirak.cli.deploy.client.push_env": AsyncMock(side_effect=not_found),
        "kirak.cli.deploy.client.upload_deploy": AsyncMock(side_effect=not_found),
    })

    assert data is None
    [problem] = problems
    assert problem.code == "PROJECT_NOT_FOUND"
    assert "project p1" in problem.message and "does not exist" in problem.message
    hint = problem.hint
    assert "kirak login" in hint and "developer access" in hint and ".kirak/project.json" in hint
    assert ("KIRAK_API_KEY" in hint) is bool(api_key)
    assert problem.next == ("" if api_key else "kirak login --no-wait")
    # project.json is committed and shared: never cleared or rewritten on this refusal
    assert not (tmp_path / "proj" / ".kirak" / "project.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("api_key, who", [(None, "dev@example.com cannot deploy to"),
                                          ("kk_test", "the account of KIRAK_API_KEY cannot deploy to")])
async def test_names_the_logged_in_account(tmp_path, monkeypatch, api_key, who):
    if api_key:
        monkeypatch.setenv("KIRAK_API_KEY", api_key)
    else:
        monkeypatch.delenv("KIRAK_API_KEY", raising=False)
    not_found = K1Error("PROJECT_NOT_FOUND", "No such project")

    _, problems, _ = await _deploy_with(tmp_path, {
        "kirak.cli.auth.token_store.get_token": MagicMock(return_value="tok"),
        "kirak.cli.auth.token_store.get_stored_email": MagicMock(return_value="dev@example.com"),
        "kirak.cli.deploy.state.load_project_state": MagicMock(return_value=ALREADY_DEPLOYED),
        "kirak.cli.deploy.client.upload_deploy": AsyncMock(side_effect=not_found),
    })

    assert who in problems[-1].message


def _recording(calls, name, answer):
    def record(*_args, **_kwargs):
        calls.append(name)
        return answer
    return AsyncMock(side_effect=record)


@pytest.mark.asyncio
async def test_a_redeploy_pushes_its_secrets_before_the_upload(tmp_path):
    """The job starts right after the upload, and its keys step reads the secret names Studio has."""
    calls = []
    data, _, _ = await _deploy_with(tmp_path, {
        "kirak.cli.auth.token_store.get_token": MagicMock(return_value="tok"),
        "kirak.cli.deploy.state.load_project_state": MagicMock(return_value=ALREADY_DEPLOYED),
        "kirak.cli.deploy.env_push.collect_push_variables": MagicMock(return_value=({"A_KEY": "v"}, [])),
        "kirak.cli.deploy.client.push_env": _recording(calls, "push", PushedSecrets(saved=["A_KEY"])),
        "kirak.cli.deploy.client.upload_deploy": _recording(calls, "upload", _fake_job()),
    })

    assert calls == ["push", "upload"]
    assert data["env_vars_pushed"] == ["A_KEY"]


@pytest.mark.asyncio
async def test_a_first_deploy_pushes_its_secrets_after_the_upload_made_the_project(tmp_path):
    calls = []
    data, _, _ = await _deploy_with(tmp_path, {
        "kirak.cli.auth.token_store.get_token": MagicMock(return_value="tok"),
        "kirak.cli.deploy.env_push.collect_push_variables": MagicMock(return_value=({"A_KEY": "v"}, [])),
        "kirak.cli.deploy.client.push_env": _recording(calls, "push", PushedSecrets(saved=["A_KEY"])),
        "kirak.cli.deploy.client.upload_deploy": _recording(calls, "upload", _fake_job()),
        "kirak.cli.deploy.client.fetch_options": AsyncMock(return_value=OPTIONS),
    })

    assert calls == ["upload", "push"]
    assert data["env_vars_pushed"] == ["A_KEY"]


@pytest.mark.asyncio
@pytest.mark.parametrize("studio_text", [
    "This extra instance costs $15.00 a month, and $7.50 is reserved for the rest of this month. "
    "Your wallet is $2.50 short: top up and deploy again.",
    "The wallet of this organization's owner does not cover this. Ask the owner to top it up.",
])
async def test_a_short_wallet_says_nothing_was_reserved(tmp_path, studio_text):
    """Studio's text names the amount (owner) or the owner (developer), and can read as if money was taken.
    A redeploy meets it when Studio must make the deleted instance again as an extra."""
    short = K1Error("WALLET_SHORT", studio_text, shortfall="2.50")

    data, problems, _ = await _deploy_with(tmp_path, {
        "kirak.cli.auth.token_store.get_token": MagicMock(return_value="tok"),
        "kirak.cli.deploy.state.load_project_state": MagicMock(return_value=ALREADY_DEPLOYED),
        "kirak.cli.deploy.client.upload_deploy": AsyncMock(side_effect=short),
    })

    assert data is None
    [problem] = [p for p in problems if p.code == "WALLET_SHORT"]
    assert problem.message == f"{studio_text} Nothing was reserved."


@pytest.mark.asyncio
async def test_gitignore_is_written_before_the_bundle_is_built(tmp_path):
    """A .gitignore edited after bundling made the first rerun a different bundle, never reused."""
    from kirak.cli.deploy.state import ensure_gitignored

    bundled = []
    bundle = tmp_path / "b.tar.gz"

    def build(root, **_kwargs):
        bundled.append((root / ".gitignore").read_text(encoding="utf-8"))
        return bundle, {}, []

    await _deploy_with(tmp_path, {
        "kirak.cli.deploy.state.ensure_gitignored": ensure_gitignored,
        "kirak.cli.deploy.bundler.build_bundle": MagicMock(side_effect=build),
    })

    assert ".kirak/deploy.json" in bundled[0]


def test_a_preview_s_result_says_when_it_expires():
    result = DeployResult(project_id="p1", version_id="1", url="https://x.kirak.dev",
                          claim_url="https://studio.kirak.io/claim/abc", expires_at="2027-01-15T09:00:00Z")
    from datetime import datetime, timezone

    local = datetime(2027, 1, 15, 9, 0, tzinfo=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
    assert any(row.startswith(f"Expires        {local} (") for row in _rows(result))


def test_the_202_of_a_new_preview_says_when_it_expires():
    job = _parse_202({"data": {"job_id": 7, "project_id": 3, "expires_at": "2027-01-15T09:00:00Z"}})
    assert job.expires_at == "2027-01-15T09:00:00Z"

# SPDX-License-Identifier: Apache-2.0
"""The result of a deploy that went live."""
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from rich.console import Console
from typer.testing import CliRunner

from kirak.cli import _app
from kirak.cli.deploy.client import DeployJobResponse, DeployResult, K1JobError, PushedSecrets
from kirak.cli.deploy.engine import build_deploy_envelope, render_deploy_result
from kirak.core.problems import warning
from tests.test_cli.project_files import PRODUCTION, PROJECT_ID
from tests.test_cli.test_deploy_instances import _deploy

CLAIM_URL = "https://studio.kirak.io/claim/abc"


def _text(result: DeployResult, claim_code=None) -> str:
    stream = io.StringIO()
    Console(file=stream, width=200, color_system=None).print(render_deploy_result(result, [], claim_code))
    return "\n".join(line.rstrip() for line in stream.getvalue().splitlines())


def _live(**fields) -> DeployResult:
    return DeployResult(project_id=PROJECT_ID, version_id="3", url="https://x.kirak.dev", **fields)


# ---- the result block

def test_a_logged_in_first_deploy_names_the_instance_and_the_files_it_wrote():
    text = _text(_live(instance_id=PRODUCTION, instance_name="production", first_deploy=True,
                       env_vars_pushed=["A_KEY"], gitignore_updated=True))

    assert text.splitlines() == [
        "ok     Your app is live.",
        "       URL            https://x.kirak.dev",
        "       Instance       production",
        "       Version        3",
        "       Secrets saved  A_KEY",
        "hint   Commit .kirak/project.json so teammates and CI deploy to this app.",
        "hint   .gitignore lists .kirak/deploy.json, this machine's deploy state: keep it out of git.",
    ]


def test_the_instance_is_named_by_its_id_when_its_name_is_unknown():
    assert "Instance       " + PRODUCTION in _text(_live(instance_id=PRODUCTION))


def test_a_first_preview_shows_the_claim_link_and_says_to_claim_it():
    text = _text(_live(claim_url=CLAIM_URL, first_deploy=True, gitignore_updated=True))

    assert "Claim link     " + CLAIM_URL in text
    assert "Claim code     kirak deploy claim-code" in text
    assert "hint   Claim it to keep it: open the claim link" in text and "logs this computer in" in text
    assert "Commit .kirak/project.json" not in text, "a preview has no project.json"
    assert "hint   .gitignore lists .kirak/deploy.json" in text, "its own hint, not part of the login one"


def test_the_claim_code_is_shown_only_when_given():
    assert "Claim code     ABCD-1234" in _text(_live(claim_url=CLAIM_URL), claim_code="ABCD-1234")


def test_a_preview_redeploy_offers_to_claim_it():
    text = _text(_live(claim_url=CLAIM_URL))

    assert "hint   Claim it to keep it: open the claim link, log in and enter the claim code." in text
    assert "Log in to keep it" not in text


def test_no_lifetime_is_invented():
    assert "Expires" not in _text(_live(claim_url=CLAIM_URL, first_deploy=True))
    local = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
    assert f"Expires        {local} (" in _text(_live(claim_url=CLAIM_URL, expires_at="2026-12-13T12:00:00Z"))


@pytest.mark.parametrize("minutes, left", [(59, "in 59 min"), (60, "in 1 h"), (95, "in 1 h 35 min"), (0, "expired")])
def test_the_expiry_is_local_time_with_the_time_left(minutes, left):
    from kirak.cli.deploy.engine import _expires_text

    now = datetime(2026, 12, 13, 11, 0, tzinfo=timezone.utc)
    expires = now + timedelta(minutes=minutes)
    local = expires.astimezone().strftime("%Y-%m-%d %H:%M")
    assert _expires_text(expires.strftime("%Y-%m-%dT%H:%M:%SZ"), now) == f"{local} ({left})"


def test_an_expiry_that_is_not_a_time_is_shown_as_studio_sent_it():
    from kirak.cli.deploy.engine import _expires_text

    assert _expires_text("soon") == "soon"


def test_custom_python_is_a_warn_line_after_the_result():
    text = _text(_live(claim_url=CLAIM_URL, restricted="custom_python_blocked", python_files=2))

    assert text.splitlines()[-2:] == [
        "warn   Custom Python is off in the preview; claim it to turn it on (2 files).",
        "       Until then, custom endpoints answer 403 INSTANCE_NOT_CLAIMED, and hooks, tools and tasks don't run.",
    ]


def test_one_file_is_singular():
    assert "(1 file)." in _text(_live(restricted="custom_python_blocked", python_files=1))


def test_secrets_studio_kept_are_one_neutral_line():
    text = _text(_live(env_vars_kept=["A_KEY", "B_KEY"]))

    assert ("       Secrets already set in Studio, kept as they are there (change them in Studio): A_KEY, B_KEY"
            in text.splitlines())
    assert "warn" not in text


def test_a_secret_studio_refused_is_a_warning_without_retry_advice():
    text = _text(_live(env_vars_refused=[{"name": "BIG", "reason": "too_large", "limit_bytes": 65536}]))

    assert "warn   Secrets Studio did not save: BIG (over its 64 KB limit)." in text.splitlines()
    assert "env push" not in text


def test_a_refused_secret_is_named_when_nothing_changed():
    text = _text(_live(unchanged=True, env_vars_refused=[{"name": "BLANK", "reason": "empty"}]))

    assert "Secrets Studio did not save: BLANK (empty)." in text


def test_the_data_a_deploy_deleted_is_a_row():
    assert "Data deleted   column posts.summary, table drafts" in _text(
        _live(accepted_data_loss=["column posts.summary", "table drafts"]))


def test_a_reused_job_says_this_is_that_deploys_result():
    assert "hint   These files were already deploying; this is that deploy's result." in _text(_live(reused=True))


def test_an_unchanged_rerun_says_nothing_changed():
    text = _text(_live(reused=True, unchanged=True, env_vars_pushed=["A_KEY"]))

    assert text.splitlines() == [
        "ok     Already live: version 3. Nothing changed since the last deploy.",
        "       URL            https://x.kirak.dev",
        "hint   Secrets saved: A_KEY. They take effect at the next deploy that changes the app.",
    ]


# ---- the JSON data

def test_the_new_keys_are_only_in_the_data_when_set():
    assert set(build_deploy_envelope(_live(), [])) == {"project_id", "version", "url"}
    data = build_deploy_envelope(_live(reused=True, unchanged=True, first_deploy=True, instance_name="production"), [])
    assert (data["reused"], data["unchanged"], data["first_deploy"], data["instance_name"]) == (
        True, True, True, "production")


@pytest.mark.asyncio
async def test_a_logged_in_first_deploy_returns_first_deploy_and_the_instance_name(tmp_path):
    from tests.test_cli.project_files import studio_text

    job = DeployJobResponse(job_id="j1", version_id="", status_url="", project_id=PROJECT_ID,
                            project_json=studio_text(PROJECT_ID))
    data, problems, _, _ = await _deploy(tmp_path, {"kirak.cli.deploy.client.upload_deploy": AsyncMock(return_value=job)},
                                         instance_type="essential")

    assert data["first_deploy"] is True and data["instance_name"] == "production"
    assert data["instance_id"] == PRODUCTION


def test_the_gitignore_line_is_shown_only_when_this_run_edited_it():
    assert ".gitignore" not in _text(_live(first_deploy=True))
    assert ".gitignore lists .kirak/deploy.json" in _text(_live(first_deploy=True, gitignore_updated=True))


@pytest.mark.asyncio
@pytest.mark.parametrize("listed, updated", [(False, True), (True, False)])
async def test_a_first_deploy_says_whether_it_edited_gitignore(tmp_path, listed, updated):
    from tests.test_cli.project_files import studio_text

    async def preflight(root, _client):
        if listed:
            (root / ".gitignore").write_text(".kirak/deploy.json\n")
        return []

    job = DeployJobResponse(job_id="j1", version_id="", status_url="", project_id=PROJECT_ID,
                            project_json=studio_text(PROJECT_ID))
    data, _, _, _ = await _deploy(tmp_path, {"kirak.cli.deploy.client.upload_deploy": AsyncMock(return_value=job),
                                             "kirak.cli.deploy.engine.run_preflight": preflight},
                                  instance_type="essential")

    assert data.get("gitignore_updated", False) is updated


@pytest.mark.asyncio
async def test_a_redeploy_is_not_a_first_deploy(tmp_path):
    data, _, _, _ = await _deploy(tmp_path, {}, file_instances={PRODUCTION: {"name": "production", "type": "essential"}})

    assert "first_deploy" not in data and "reused" not in data and data["instance_name"] == "production"


@pytest.mark.asyncio
async def test_a_reused_job_returns_reused_and_unchanged(tmp_path):
    job = DeployJobResponse(job_id="j1", version_id="", status_url="", project_id=PROJECT_ID, existing_job=True)
    result = DeployResult(project_id=PROJECT_ID, version_id="2", url="https://x.kirak.dev", unchanged=True)
    data, _, _, _ = await _deploy(tmp_path, {"kirak.cli.deploy.client.upload_deploy": AsyncMock(return_value=job),
                                             "kirak.cli.deploy.client.track_progress": AsyncMock(return_value=result)},
                                  file_instances={PRODUCTION: {"name": "production", "type": "essential"}})

    assert data["reused"] is True and data["unchanged"] is True


@pytest.mark.asyncio
async def test_a_preview_redeploy_keeps_its_claim_link(tmp_path):
    state = {"claim_token": "ct", "claim_code": "ABCD-1234", "claim_url": CLAIM_URL, "preview_project_id": "pp",
             "parent_version": "1"}
    with patch("kirak.cli.deploy.state.load_deploy_state", MagicMock(return_value=state)):
        data, _, _, _ = await _deploy(tmp_path, {"kirak.cli.deploy.client.push_env": AsyncMock(return_value=PushedSecrets())},
                                      logged_in=False)

    assert data["claim_url"] == CLAIM_URL and "claim_code" not in data


@pytest.mark.asyncio
async def test_missing_keys_come_first_with_what_to_do(tmp_path):
    result = DeployResult(project_id=PROJECT_ID, version_id="2", url="https://x.kirak.dev", warnings=[
        warning("FREE_TIER_LOCAL_STORAGE", "No disk on the free tier"),
        warning("MISSING_KEYS", "Keys the project needs are not set in Studio: STRIPE_KEY")])
    preflight = [warning("UPDATE_AVAILABLE", "A newer Kirak is out")]
    _, problems, _, _ = await _deploy(tmp_path, {
        "kirak.cli.deploy.client.track_progress": AsyncMock(return_value=result),
        "kirak.cli.deploy.engine.run_preflight": AsyncMock(return_value=preflight)},
        file_instances={PRODUCTION: {"name": "production", "type": "essential"}})

    assert [p.code for p in problems] == ["MISSING_KEYS", "UPDATE_AVAILABLE", "FREE_TIER_LOCAL_STORAGE"]
    missing = problems[0]
    assert missing.message == "Keys the project needs are not set in Studio: STRIPE_KEY"
    assert missing.hint == ("Your app is live, but the parts that use these keys will fail. "
                            "Add them in Studio or run `kirak env push`.")


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [True, False])
async def test_a_key_saved_in_studio_is_not_called_missing_once_live(tmp_path, live):
    """The local check reads only this computer's .env; Studio's MISSING_KEYS counts the keys saved there."""
    result = DeployResult(project_id=PROJECT_ID, version_id="2", url="https://x.kirak.dev")
    track = AsyncMock(return_value=result) if live else AsyncMock(side_effect=K1JobError("DEPLOY_FAILED", "It stopped"))
    _, problems, _, _ = await _deploy(tmp_path, {
        "kirak.cli.deploy.client.track_progress": track,
        "kirak.cli.deploy.engine.run_preflight": AsyncMock(return_value=[
            warning("env_missing", "STRIPE_KEY is not set", path="STRIPE_KEY"), warning("unused_model", "x")])},
        file_instances={PRODUCTION: {"name": "production", "type": "essential"}})

    codes = [p.code for p in problems]
    assert "unused_model" in codes and ("env_missing" in codes) is not live


@pytest.mark.asyncio
async def test_uncommitted_code_is_its_own_line_with_its_consequence(tmp_path):
    result = DeployResult(project_id=PROJECT_ID, version_id="2", url="https://x.kirak.dev", warnings=[
        warning("SCHEDULER_SEED_FAILED", "The version is live, but its scheduled jobs were not set up."),
        warning("UNCOMMITTED_CHANGES", "Deployed with uncommitted changes: this version has no commit"),
        warning("MISSING_KEYS", "Keys the project needs are not set in Studio: STRIPE_KEY")])
    _, problems, _, _ = await _deploy(tmp_path, {"kirak.cli.deploy.client.track_progress": AsyncMock(return_value=result)},
                                      file_instances={PRODUCTION: {"name": "production", "type": "essential"}})

    assert [p.code for p in problems] == ["MISSING_KEYS", "UNCOMMITTED_CHANGES", "SCHEDULER_SEED_FAILED"]
    assert problems[1].severity == "warning"
    assert problems[1].message == ("Deployed from uncommitted code: commit and push it, or teammates' next deploy "
                                   "stops with DEPLOY_AHEAD and git pull cannot fix it")


@pytest.mark.parametrize("code", ["UNCOMMITTED_CHANGES", "ENV_FILE_IGNORED", "ENV_FILE_UNREADABLE",
                                  "SCHEDULER_SEED_FAILED", "DATA_BROWSER_NOT_CONNECTED"])
def test_studios_warnings_merge_when_they_say_the_same(code):
    from kirak.cli import output

    stream = io.StringIO()
    Console(file=stream, width=1000, color_system=None).print(
        output.problems_view([warning(code, "same"), warning(code, "same"), warning(code, "other")]))
    assert stream.getvalue() == "warn   same (2 warnings)\nwarn   other\n"

# ---- kirak deploy, off a terminal

runner = CliRunner()


def _project_with_claim_code(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / ".kirak").mkdir(parents=True)
    (root / "kirak.json").write_text('{"name": "test"}')
    (root / ".kirak" / "deploy.json").write_text(json.dumps({"claim_code": "ABCD-1234", "claim_url": CLAIM_URL}))
    return root


_PREVIEW = {"project_id": "pp", "version": "1", "url": "https://x.kirak.dev", "claim_url": CLAIM_URL,
            "first_deploy": True}


def test_off_a_terminal_the_claim_code_is_never_printed(tmp_path):
    root = _project_with_claim_code(tmp_path)
    with patch("kirak.cli.deploy.engine.execute_deploy", return_value=(_PREVIEW, [])):
        result = runner.invoke(_app, ["deploy", "--dir", str(root)])

    assert result.exit_code == 0, result.output
    assert "ABCD-1234" not in result.output
    assert "Claim code     kirak deploy claim-code" in result.output
    assert "Claim it to keep it" in result.output


def test_in_a_terminal_the_claim_code_is_printed(tmp_path):
    root = _project_with_claim_code(tmp_path)
    with patch("kirak.cli.deploy.engine.execute_deploy", return_value=(_PREVIEW, [])), \
            patch("kirak.cli.commands.deploy._interactive", return_value=True), \
            patch("kirak.cli.deploy.progress._stdout_terminal", return_value=True):
        result = runner.invoke(_app, ["deploy", "--dir", str(root)])

    assert "Claim code     ABCD-1234" in result.output


def test_the_json_keeps_the_claim_link_and_never_the_code(tmp_path):
    root = _project_with_claim_code(tmp_path)
    with patch("kirak.cli.deploy.engine.execute_deploy", return_value=(_PREVIEW, [])):
        result = runner.invoke(_app, ["deploy", "--json", "--dir", str(root)])

    data = json.loads(result.stdout)["data"]
    assert data["claim_url"] == CLAIM_URL and "ABCD-1234" not in result.output


@pytest.mark.asyncio
async def test_a_preview_s_result_names_the_instance_studio_deployed_to(tmp_path):
    """A preview has no .kirak/project.json: the instance comes from Studio's job status."""
    deployment = {"id": "i9", "name": "my-app", "target": "edge", "size": None, "url": "https://x.kirak.dev"}
    done = DeployResult(project_id=PROJECT_ID, version_id="1", url="https://x.kirak.dev", deployment=deployment)
    data, _, _, _ = await _deploy(tmp_path, {"kirak.cli.deploy.client.track_progress": AsyncMock(return_value=done)},
                                  logged_in=False)

    assert (data["instance_id"], data["instance_name"]) == ("i9", "my-app")


@pytest.mark.parametrize("target, shown", [("essential", True), ("dedicated", True), ("edge", False), (None, False)])
def test_a_paid_instance_s_result_says_how_to_see_its_logs(target, shown):
    """App logs are the paid targets' (APP_LOGS_UNSUPPORTED on Edge); the target comes from Studio's deployment."""
    deployment = {"id": "i1", "name": "production", "target": target} if target else None
    text = _text(_live(instance_name="production", deployment=deployment))

    assert ("       View logs      kirak logs --app --instance production" in text.splitlines()) is shown


@pytest.mark.parametrize("target, shown", [("essential", "Essential"), ("edge", "Edge"), ("dedicated", "Dedicated server"),
                                           ("byoc", "Own cloud")])
def test_the_result_names_the_type_deployed_to(target, shown):
    """Without --type the user did not choose it: Studio took the plan's one included type."""
    text = _text(_live(instance_name="production", deployment={"id": "i1", "target": target}))
    preview = _text(_live(claim_url="https://studio.test/claim/x", deployment={"id": "i1", "target": "edge"}))

    assert f"       Type           {shown}" in text.splitlines() and "  Type " not in preview


def test_kirak_deploy_prints_the_view_logs_row_of_a_paid_instance(tmp_path):
    """The command renders the envelope, not the DeployResult: the target Studio deployed to must survive it."""
    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text("{}", encoding="utf-8")
    deployment = {"id": "i1", "name": "production", "target": "elastic"}
    done = _live(instance_id="i1", instance_name="production", deployment=deployment)
    with patch("kirak.cli.deploy.engine.execute_deploy", return_value=(build_deploy_envelope(done, []), [])):
        result = runner.invoke(_app, ["deploy", "--no-input", "--dir", str(root)])

    assert "kirak logs --app --instance production" in result.output

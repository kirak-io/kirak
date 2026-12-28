# SPDX-License-Identifier: Apache-2.0
"""`kirak deploy` names one of the project's instances (Studio's list), and .kirak/project.json is Studio's
text."""
import json
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from kirak.cli.deploy.client import DeployJobResponse, DeployResult, K1Error, K1JobError, PushedSecrets, _parse_202
from kirak.cli.deploy.engine import execute_deploy
from kirak.cli.deploy.instances import INSTANCE_NOT_FOUND, INSTANCE_REQUIRED, pick
from tests.test_cli.project_files import PRODUCTION, PROJECT_ID, STAGING, instance_list, studio_text, write_studio_file

TWO = {PRODUCTION: {"name": "production", "type": "essential"}, STAGING: {"name": "staging", "type": "elastic"}}


def _job(project_json=None) -> DeployJobResponse:
    return DeployJobResponse(job_id="j1", version_id="", status_url="", project_id=PROJECT_ID,
                             project_json=project_json)


async def _deploy(tmp_path: Path, overrides: dict, file_instances=None, logged_in=True, **kwargs):
    """execute_deploy on a real folder with the network faked: (data, problems, mocks by name, root)."""
    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text('{"name": "test"}')
    if file_instances is not None:
        write_studio_file(root, PROJECT_ID, file_instances)
    bundle = tmp_path / "b.tar.gz"
    bundle.write_bytes(b"x")
    patches = {
        "kirak.cli.deploy.engine.run_preflight": AsyncMock(return_value=[]),
        "kirak.cli.auth.token_store.get_token": MagicMock(return_value="tok" if logged_in else None),
        "kirak.cli.deploy.git.get_git_metadata": MagicMock(return_value=None),
        "kirak.cli.deploy.bundler.build_bundle": MagicMock(return_value=(bundle, {}, [])),
        "kirak.cli.deploy.bundler.discard_bundle": MagicMock(),
        "kirak.cli.deploy.client.upload_deploy": AsyncMock(return_value=_job()),
        "kirak.cli.deploy.client.fetch_instances": AsyncMock(return_value=instance_list(PROJECT_ID, file_instances)),
        "kirak.cli.deploy.client.push_env": AsyncMock(return_value=PushedSecrets(saved=["A_KEY"])),
        "kirak.cli.deploy.env_push.collect_push_variables": MagicMock(return_value=({"A_KEY": "v"}, [])),
        "kirak.cli.deploy.client.track_progress": AsyncMock(
            return_value=DeployResult(project_id=PROJECT_ID, version_id="2", url="https://x.kirak.dev")),
        **overrides,
    }
    with ExitStack() as stack:
        for name, mock in patches.items():
            stack.enter_context(patch(name, mock))
        data, problems = await execute_deploy(root, **kwargs)
    return data, problems, {name.rsplit(".", 1)[1]: mock for name, mock in patches.items()}, root


def _project_json(root: Path) -> str:
    return (root / ".kirak" / "project.json").read_text(encoding="utf-8")


# ---- pick: --instance against a list

def test_pick_takes_the_only_instance():
    rows = instance_list()["instances"]
    assert pick(rows, None) == (PRODUCTION, None)


def test_pick_by_name_or_id():
    rows = instance_list(instances=TWO)["instances"]
    assert pick(rows, "staging") == (STAGING, None)
    assert pick(rows, PRODUCTION) == (PRODUCTION, None)


def test_pick_with_several_and_none_named_asks_for_one():
    instance_id, problem = pick(instance_list(instances=TWO)["instances"], None)
    assert instance_id is None and problem.code == INSTANCE_REQUIRED
    assert "--instance" in problem.message and "production" in problem.message and "staging" in problem.message


def test_pick_a_name_two_instances_share_needs_the_id():
    rows = [{"id": "a", "name": "web", "target": "essential"}, {"id": "b", "name": "web", "target": "elastic"}]
    instance_id, problem = pick(rows, "web")
    assert instance_id is None and problem.code == INSTANCE_REQUIRED and "a, b" in problem.message


def test_pick_an_unknown_name_lists_the_instances():
    instance_id, problem = pick(instance_list(instances=TWO)["instances"], "prod")
    assert instance_id is None and problem.code == INSTANCE_NOT_FOUND
    assert "production (essential)" in problem.message


@pytest.mark.parametrize("wanted", ["Staging", "STAGING"])
def test_pick_a_name_in_another_case(wanted):
    """Studio's instance names are the user's own words: `--instance staging` finds `Staging`."""
    assert pick(instance_list(instances=TWO)["instances"], wanted) == (STAGING, None)


def test_an_exact_name_wins_over_one_in_another_case():
    rows = [{"id": "a", "name": "Staging", "target": "elastic"}, {"id": "b", "name": "staging", "target": "elastic"}]

    assert pick(rows, "staging") == ("b", None)
    instance_id, problem = pick(rows, "STAGING")
    assert instance_id is None and problem.code == INSTANCE_REQUIRED and "a, b" in problem.message


def test_pick_without_instances_leaves_it_to_studio():
    assert pick([], None) == (None, None)


# ---- the 202 answer

def test_the_202_carries_studios_project_json():
    assert _parse_202({"data": {"job_id": "j", "project_id": "p", "project_json": "{}\n"}}).project_json == "{}\n"
    assert _parse_202({"data": {"job_id": "j", "project_id": "p"}}).project_json is None


# ---- redeploy: which instance

@pytest.mark.asyncio
async def test_a_redeploy_names_its_only_instance_on_the_upload_and_the_secret_push(tmp_path):
    data, problems, mocks, _ = await _deploy(tmp_path, {}, file_instances={PRODUCTION: TWO[PRODUCTION]})

    assert problems == [] and data["instance_id"] == PRODUCTION
    assert mocks["upload_deploy"].await_args.kwargs["instance_id"] == PRODUCTION
    assert mocks["push_env"].await_args.args[3] == PRODUCTION


@pytest.mark.asyncio
async def test_several_instances_and_none_named_deploy_nothing_and_list_them(tmp_path):
    data, problems, mocks, _ = await _deploy(tmp_path, {}, file_instances=TWO)

    assert [p.code for p in problems] == [INSTANCE_REQUIRED]
    assert sorted(row["name"] for row in data["instances"]) == ["production", "staging"]
    mocks["upload_deploy"].assert_not_awaited()
    mocks["push_env"].assert_not_awaited()


@pytest.mark.asyncio
async def test_instance_picks_one_of_several_by_name(tmp_path):
    data, problems, mocks, _ = await _deploy(tmp_path, {}, file_instances=TWO, instance="staging")

    assert problems == [] and data["instance_id"] == STAGING
    assert mocks["upload_deploy"].await_args.kwargs["instance_id"] == STAGING


@pytest.mark.asyncio
async def test_no_wait_names_the_url_of_the_instance_it_deploys(tmp_path):
    """A redeploy's address is in Studio's instance list; --no-wait returned none."""
    data, problems, _, _ = await _deploy(tmp_path, {}, file_instances=TWO, instance="staging", wait=False)

    assert data["status"] == "running" and data["url"] == "https://staging.kirak.dev"


@pytest.mark.asyncio
async def test_no_wait_has_no_url_for_an_instance_studio_has_not_deployed(tmp_path):
    listing = instance_list(PROJECT_ID, TWO)
    for row in listing["instances"]:
        row["url"] = None
    data, _, _, _ = await _deploy(tmp_path, {"kirak.cli.deploy.client.fetch_instances": AsyncMock(return_value=listing)},
                                  file_instances=TWO, instance="staging", wait=False)

    assert data["status"] == "running" and "url" not in data


@pytest.mark.asyncio
async def test_an_instance_the_project_has_not_got_deploys_nothing(tmp_path):
    data, problems, mocks, _ = await _deploy(tmp_path, {}, file_instances=TWO, instance="prod")

    assert [p.code for p in problems] == [INSTANCE_NOT_FOUND]
    mocks["upload_deploy"].assert_not_awaited()


@pytest.mark.asyncio
async def test_instance_without_a_login_is_refused(tmp_path):
    data, problems, mocks, _ = await _deploy(tmp_path, {}, logged_in=False, instance="staging")

    assert data is None and [p.code for p in problems] == ["NOT_LOGGED_IN"]
    mocks["upload_deploy"].assert_not_awaited()


@pytest.mark.asyncio
async def test_instance_on_a_first_deploy_is_refused(tmp_path):
    """Studio names a new project's draft from kirak.json; there is no instance to name yet."""
    data, problems, mocks, _ = await _deploy(tmp_path, {}, instance="staging")

    assert data is None and [p.code for p in problems] == [INSTANCE_NOT_FOUND]
    mocks["upload_deploy"].assert_not_awaited()


@pytest.mark.asyncio
async def test_a_project_the_account_cannot_deploy_stops_at_the_instance_list(tmp_path):
    gone = AsyncMock(side_effect=K1Error("PROJECT_NOT_FOUND", "No such project"))
    data, problems, mocks, root = await _deploy(tmp_path, {"kirak.cli.deploy.client.fetch_instances": gone},
                                                file_instances=TWO)

    assert data is None and [p.code for p in problems] == ["PROJECT_NOT_FOUND"]
    assert PROJECT_ID in problems[0].message
    mocks["upload_deploy"].assert_not_awaited()
    assert _project_json(root) == studio_text(PROJECT_ID, TWO)


# ---- project.json is Studio's text

@pytest.mark.asyncio
async def test_a_redeploy_writes_studios_new_text_after_success(tmp_path):
    later = {**TWO, "0193f7d9-0000-7000-8000-000000000004": {"name": "preview", "type": "edge"}}
    listing = AsyncMock(side_effect=[instance_list(PROJECT_ID, TWO), instance_list(PROJECT_ID, later)])
    data, problems, _, root = await _deploy(tmp_path, {"kirak.cli.deploy.client.fetch_instances": listing},
                                            file_instances=TWO, instance="staging")

    assert data is not None and problems == []
    assert _project_json(root) == studio_text(PROJECT_ID, later)


@pytest.mark.asyncio
async def test_a_file_studio_cannot_refresh_is_kept_with_a_warning(tmp_path):
    listing = AsyncMock(side_effect=[instance_list(PROJECT_ID, TWO), K1Error("STUDIO_UNREACHABLE", "down")])
    data, problems, _, root = await _deploy(tmp_path, {"kirak.cli.deploy.client.fetch_instances": listing},
                                            file_instances=TWO, instance="staging")

    assert data is not None
    assert [(p.code, p.severity) for p in problems] == [("PROJECT_JSON_NOT_UPDATED", "warning")]
    assert _project_json(root) == studio_text(PROJECT_ID, TWO)


@pytest.mark.asyncio
async def test_a_logged_in_first_deploy_writes_the_202s_file_before_polling(tmp_path):
    seen = []

    async def track(*_args, **_named):
        seen.append(_project_json(root_holder[0]))
        return DeployResult(project_id=PROJECT_ID, version_id="1", url="https://x.kirak.dev")

    root_holder = [tmp_path / "proj"]
    data, problems, mocks, root = await _deploy(tmp_path, {
        "kirak.cli.deploy.client.upload_deploy": AsyncMock(return_value=_job(studio_text())),
        "kirak.cli.deploy.client.track_progress": AsyncMock(side_effect=track),
    }, instance_type="essential")

    assert data is not None and problems == []
    assert seen == [studio_text()]
    # The draft the first deploy made gets the secrets
    assert mocks["push_env"].await_args.args[3] == PRODUCTION


@pytest.mark.asyncio
async def test_a_first_deploy_without_studios_file_stops_before_a_second_project_is_made(tmp_path):
    data, problems, mocks, root = await _deploy(tmp_path, {
        "kirak.cli.deploy.client.upload_deploy": AsyncMock(return_value=_job(None)),
    }, instance_type="essential")

    assert data is None and [p.code for p in problems] == ["PROJECT_JSON_INVALID"]
    assert "j1" in problems[0].message and "second project" in problems[0].message
    mocks["track_progress"].assert_not_awaited()
    assert not (root / ".kirak" / "project.json").exists()


@pytest.mark.asyncio
async def test_an_old_cli_project_json_is_refused_not_read_as_no_project(tmp_path):
    from kirak.core.problems import CommandError

    root = tmp_path / "proj"
    (root / ".kirak").mkdir(parents=True)
    (root / ".kirak" / "project.json").write_text(
        json.dumps({"deployments": {"production": {"project_id": PROJECT_ID}}}), encoding="utf-8")
    with patch("kirak.cli.deploy.engine.run_preflight", AsyncMock(return_value=[])), \
         patch("kirak.cli.deploy.client.upload_deploy", AsyncMock()) as upload:
        with pytest.raises(CommandError) as raised:
            await execute_deploy(root)
    assert raised.value.code == "PROJECT_JSON_INVALID"
    upload.assert_not_awaited()


# ---- Studio's refusals carry their details

@pytest.mark.asyncio
async def test_an_instance_deleted_while_deploying_is_named(tmp_path):
    refusal = K1Error("INSTANCE_NOT_FOUND", "This project has no such instance",
                      instances=[{"id": PRODUCTION, "name": "production"}])
    data, problems, _, _ = await _deploy(tmp_path, {"kirak.cli.deploy.client.upload_deploy": AsyncMock(side_effect=refusal)},
                                         file_instances=TWO, instance="staging")

    assert data is None and [p.code for p in problems] == [INSTANCE_NOT_FOUND]
    assert "production" in problems[0].message


@pytest.mark.asyncio
async def test_needs_attention_names_the_missing_keys_and_where_to_fix_them(tmp_path):
    refusal = K1JobError("NEEDS_ATTENTION", "This instance's settings need attention before it can deploy",
                         missing=["STRIPE_SECRET_KEY"], instance_id=STAGING,
                         settings_url="https://studio.kirak.io/projects/x/config?instance_id=s",
                         problems=[{"code": "provider_missing", "path": "payments", "severity": "error",
                                    "message": "payments has no provider"}])
    data, problems, _, _ = await _deploy(tmp_path, {"kirak.cli.deploy.client.track_progress": AsyncMock(side_effect=refusal)},
                                         file_instances=TWO, instance="staging")

    assert [p.code for p in problems] == ["NEEDS_ATTENTION", "provider_missing"]
    assert "STRIPE_SECRET_KEY" in problems[0].message
    assert "https://studio.kirak.io/projects/x/config?instance_id=s" in problems[0].hint


# ---- The instance menu and a new instance

QA = "0193f7e1-0000-7000-8000-000000000005"
WITH_QA = {**TWO, QA: {"name": "qa", "type": "elastic"}}


def _draft_made(instances=WITH_QA, status="draft"):
    """Studio after the draft endpoint: the list (and project.json) holds the new draft."""
    return {"kirak.cli.deploy.client.create_draft": AsyncMock(
                return_value={"id": QA, "name": "qa", "target": "elastic", "status": status}),
            "kirak.cli.deploy.client.fetch_instances": AsyncMock(side_effect=[
                instance_list(PROJECT_ID, TWO), instance_list(PROJECT_ID, instances),
                instance_list(PROJECT_ID, instances)])}


def _asking(**answers):
    return MagicMock(**{name: MagicMock(return_value=value) for name, value in answers.items()})


@pytest.mark.asyncio
async def test_a_new_instance_name_with_type_makes_a_draft_and_deploys_to_it(tmp_path):
    seen = []
    patches = _draft_made()

    async def upload(*_args, **kwargs):
        seen.append(_project_json(tmp_path / "proj"))
        return _job()

    data, problems, mocks, root = await _deploy(tmp_path, {**patches,
                                                           "kirak.cli.deploy.client.upload_deploy": AsyncMock(
                                                               side_effect=upload)},
                                                file_instances=TWO, instance="qa", instance_type="elastic")

    assert problems == [] and data["instance_id"] == QA
    mocks["create_draft"].assert_awaited_once()
    assert mocks["create_draft"].await_args.args[2:4] == ("elastic", "qa")
    sent = mocks["upload_deploy"].await_args.kwargs
    assert sent["instance_id"] == QA and "host" not in sent, "the draft knows its type"
    # Written before the upload: a rerun after an interruption finds the draft by name (7.6)
    assert seen == [studio_text(PROJECT_ID, WITH_QA)]
    assert mocks["push_env"].await_args.args[3] == QA


@pytest.mark.asyncio
async def test_a_rerun_finds_the_draft_by_name_and_makes_no_second_one(tmp_path):
    listing = AsyncMock(return_value=instance_list(PROJECT_ID, WITH_QA))
    create = AsyncMock()
    data, problems, mocks, _ = await _deploy(tmp_path, {"kirak.cli.deploy.client.fetch_instances": listing,
                                                        "kirak.cli.deploy.client.create_draft": create},
                                             file_instances=WITH_QA, instance="qa", instance_type="elastic")

    create.assert_not_awaited()
    assert data["instance_id"] == QA
    assert [p.code for p in problems] == ["PLACEMENT_IGNORED"]


@pytest.mark.asyncio
async def test_a_name_in_another_case_with_type_makes_no_second_instance(tmp_path):
    """`--instance qa` with Studio's `QA` would have made a second instance `qa`."""
    named_qa = {**TWO, QA: {"name": "QA", "type": "elastic"}}
    create = AsyncMock()
    data, problems, mocks, _ = await _deploy(tmp_path, {
        "kirak.cli.deploy.client.fetch_instances": AsyncMock(return_value=instance_list(PROJECT_ID, named_qa)),
        "kirak.cli.deploy.client.create_draft": create}, file_instances=named_qa, instance="qa", instance_type="elastic")

    create.assert_not_awaited()
    assert data["instance_id"] == QA and mocks["upload_deploy"].await_args.kwargs["instance_id"] == QA


@pytest.mark.asyncio
async def test_an_unknown_name_without_type_says_how_to_make_it(tmp_path):
    data, problems, mocks, _ = await _deploy(tmp_path, {"kirak.cli.deploy.client.create_draft": AsyncMock()},
                                             file_instances=TWO, instance="qa")

    assert [p.code for p in problems] == [INSTANCE_NOT_FOUND]
    assert "--instance qa --type TYPE" in problems[0].message and "production (essential)" in problems[0].message
    mocks["create_draft"].assert_not_awaited()
    mocks["upload_deploy"].assert_not_awaited()


@pytest.mark.asyncio
async def test_a_draft_studio_refuses_deploys_nothing(tmp_path):
    refused = AsyncMock(side_effect=K1Error("NOT_DEPLOYABLE", "Studio cannot make this instance here"))
    data, problems, mocks, root = await _deploy(tmp_path, {"kirak.cli.deploy.client.create_draft": refused},
                                                file_instances=TWO, instance="qa", instance_type="edge")

    assert data is None and [p.code for p in problems] == ["NOT_DEPLOYABLE"]
    mocks["upload_deploy"].assert_not_awaited()
    assert _project_json(root) == studio_text(PROJECT_ID, TWO)


@pytest.mark.asyncio
async def test_a_new_own_cloud_instance_sends_its_cloud_to_the_draft(tmp_path):
    data, problems, mocks, _ = await _deploy(tmp_path, _draft_made(), file_instances=TWO, instance="qa",
                                             instance_type="own-cloud", cloud="aws", region="eu-west-1")

    assert problems == []
    assert mocks["create_draft"].await_args.args[2:] == ("byoc", "qa", None, "aws", "eu-west-1")
    assert "cloud" not in mocks["upload_deploy"].await_args.kwargs, "the draft knows its cloud"


@pytest.mark.asyncio
async def test_several_instances_in_a_terminal_ask_which(tmp_path):
    prompter = _asking(choose_instance=STAGING)
    data, problems, mocks, _ = await _deploy(tmp_path, {}, file_instances=TWO, prompter=prompter)

    assert problems == [] and data["instance_id"] == STAGING
    assert [row["name"] for row in prompter.choose_instance.call_args.args[0]] == ["production", "staging"]


@pytest.mark.asyncio
async def test_new_instance_from_the_menu_asks_only_its_name(tmp_path):
    from kirak.cli.deploy.menus import NEW_INSTANCE

    prompter = _asking(choose_instance=NEW_INSTANCE, name_instance="qa")
    data, problems, mocks, _ = await _deploy(tmp_path, _draft_made(), file_instances=TWO, prompter=prompter)

    assert problems == [] and data["instance_id"] == QA
    assert mocks["create_draft"].await_args.args[2:] == (None, "qa", None, None, None)
    assert mocks["upload_deploy"].await_args.kwargs["instance_id"] == QA


@pytest.mark.asyncio
async def test_cancelling_the_menu_deploys_nothing(tmp_path):
    from kirak.cli.deploy.menus import Cancelled

    prompter = MagicMock(choose_instance=MagicMock(side_effect=Cancelled()))
    data, problems, mocks, _ = await _deploy(tmp_path, {}, file_instances=TWO, prompter=prompter)

    assert data is None and [p.code for p in problems] == ["CANCELLED"]
    mocks["upload_deploy"].assert_not_awaited()


@pytest.mark.asyncio
async def test_one_instance_is_not_asked_about(tmp_path):
    prompter = _asking(choose_instance=PRODUCTION)
    data, problems, _, _ = await _deploy(tmp_path, {}, file_instances={PRODUCTION: TWO[PRODUCTION]}, prompter=prompter)

    assert data["instance_id"] == PRODUCTION
    prompter.choose_instance.assert_not_called()


@pytest.mark.asyncio
async def test_choose_asks_even_with_one_instance(tmp_path):
    prompter = _asking(choose_instance=PRODUCTION)
    await _deploy(tmp_path, {}, file_instances={PRODUCTION: TWO[PRODUCTION]}, prompter=prompter, choose=True)

    prompter.choose_instance.assert_called_once()


@pytest.mark.asyncio
async def test_choose_off_a_terminal_lists_the_instances(tmp_path):
    data, problems, mocks, _ = await _deploy(tmp_path, {}, file_instances={PRODUCTION: TWO[PRODUCTION]}, choose=True)

    assert [p.code for p in problems] == [INSTANCE_REQUIRED] and data["needs"]["code"] == INSTANCE_REQUIRED
    mocks["upload_deploy"].assert_not_awaited()


@pytest.mark.asyncio
async def test_a_data_loss_retry_goes_to_the_instance_the_menu_chose_without_asking_again(tmp_path):
    track = AsyncMock(side_effect=[K1JobError("DATA_LOSS_BLOCKED", "drops", drops=["users"]),
                                   DeployResult(project_id=PROJECT_ID, version_id="2", url="https://x.kirak.dev")])
    prompter = _asking(choose_instance=STAGING, confirm_data_loss=True)
    data, problems, mocks, _ = await _deploy(tmp_path, {"kirak.cli.deploy.client.track_progress": track},
                                             file_instances=TWO, prompter=prompter)

    assert data is not None and problems == []
    prompter.choose_instance.assert_called_once()
    assert [call.kwargs["instance_id"] for call in mocks["upload_deploy"].await_args_list] == [STAGING, STAGING]


# ---- Studio's newer changes, asked in a terminal

def _studio_ahead():
    return {"kirak.cli.deploy.conflict._is_ancestor": MagicMock(return_value=False),
            "kirak.cli.deploy.conflict._commit_exists": MagicMock(return_value=True)}


@pytest.mark.asyncio
async def test_replace_uploads_again_discarding_studios_changes(tmp_path):
    upload = AsyncMock(side_effect=[K1Error("STUDIO_AHEAD", "Studio is ahead", commit_sha="b" * 40), _job()])
    prompter = _asking(replace_studio_changes=True)
    data, problems, mocks, _ = await _deploy(tmp_path, {**_studio_ahead(), "kirak.cli.deploy.client.upload_deploy": upload},
                                             file_instances={PRODUCTION: TWO[PRODUCTION]}, prompter=prompter)

    assert data is not None and problems == []
    assert [call.kwargs["discard_studio_changes"] for call in upload.await_args_list] == [False, True]


@pytest.mark.asyncio
async def test_get_them_stops_with_the_pull(tmp_path):
    upload = AsyncMock(side_effect=K1Error("STUDIO_AHEAD", "Studio is ahead", commit_sha="b" * 40))
    prompter = _asking(replace_studio_changes=False)
    data, problems, _, _ = await _deploy(tmp_path, {**_studio_ahead(), "kirak.cli.deploy.client.upload_deploy": upload},
                                         file_instances={PRODUCTION: TWO[PRODUCTION]}, prompter=prompter)

    assert [p.code for p in problems] == ["STUDIO_AHEAD"] and data["needs"]["code"] == "STUDIO_AHEAD"
    assert upload.await_count == 1


@pytest.mark.asyncio
async def test_cancel_is_cancelled(tmp_path):
    from kirak.cli.deploy.menus import Cancelled

    upload = AsyncMock(side_effect=K1Error("STUDIO_AHEAD", "Studio is ahead", commit_sha="b" * 40))
    prompter = MagicMock(replace_studio_changes=MagicMock(side_effect=Cancelled()))
    data, problems, _, _ = await _deploy(tmp_path, {**_studio_ahead(), "kirak.cli.deploy.client.upload_deploy": upload},
                                         file_instances={PRODUCTION: TWO[PRODUCTION]}, prompter=prompter)

    assert data is None and [p.code for p in problems] == ["CANCELLED"]

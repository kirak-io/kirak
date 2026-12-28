# SPDX-License-Identifier: Apache-2.0
"""One unclaimed preview per machine, and the login its claim approves."""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from kirak.cli.auth import device_flow, token_store
from kirak.cli.deploy import machine_preview
from kirak.cli.deploy.client import STUDIO_URL, DeployJobResponse, K1Error
from kirak.cli.deploy.engine import execute_deploy
from tests.test_cli.test_deploy_engine import _base_patches, _fake_result, _project

# The real ones: conftest.py stubs them for every other test
REAL_START = machine_preview.start_claim_login
REAL_FINISH = machine_preview.finish_claim_login

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
IN_AN_HOUR = (NOW + timedelta(hours=1)).isoformat()
CLAIM_URL = "https://studio.example/claim/abc"


def _remember(folder, expires_at=IN_AN_HOUR):
    machine_preview.remember(STUDIO_URL, "p0", folder, CLAIM_URL, expires_at)


class TestTheRecord:
    def test_another_folders_preview_in_its_hour_is_pending(self, tmp_path):
        _remember(tmp_path / "first")
        record = machine_preview.pending(STUDIO_URL, tmp_path / "second", now=NOW)
        assert record["claim_url"] == CLAIM_URL and record["project_id"] == "p0"

    def test_the_same_folder_is_never_held_back(self, tmp_path):
        _remember(tmp_path / "first")
        assert machine_preview.pending(STUDIO_URL, tmp_path / "first", now=NOW) is None

    def test_an_expired_preview_is_forgotten(self, tmp_path):
        _remember(tmp_path / "first", expires_at=(NOW - timedelta(minutes=1)).isoformat())
        assert machine_preview.pending(STUDIO_URL, tmp_path / "second", now=NOW) is None
        assert not token_store.config_file(machine_preview.FILE_NAME).exists()

    def test_a_claimed_preview_is_forgotten(self, tmp_path):
        _remember(tmp_path / "first")
        machine_preview.forget()
        assert machine_preview.pending(STUDIO_URL, tmp_path / "second", now=NOW) is None

    def test_another_studios_preview_does_not_count(self, tmp_path):
        _remember(tmp_path / "first")
        assert machine_preview.pending("https://other.example", tmp_path / "second", now=NOW) is None


class TestAPreviewClaimedElsewhere:
    """Claimed without logging the CLI in, nothing on this machine says so: Studio is asked."""

    @pytest.fixture
    def ask(self, tmp_path, monkeypatch):
        machine_preview.remember(STUDIO_URL, "p0", tmp_path / "first", CLAIM_URL, IN_AN_HOUR, "ct-1")

        def ask(answer):
            studio = MagicMock(side_effect=answer)
            monkeypatch.setattr(machine_preview, "studio_request", studio)
            return machine_preview.pending(STUDIO_URL, tmp_path / "second", now=NOW), studio
        return ask

    @pytest.mark.parametrize("answer", [
        K1Error("NOT_LOGGED_IN", "This preview has been claimed", reason="claimed"),
        K1Error("PROJECT_NOT_FOUND", "No such project", reason="expired"),
    ])
    def test_a_preview_studio_says_is_over_is_forgotten(self, ask, answer):
        record, studio = ask(answer)
        assert record is None
        assert not token_store.config_file(machine_preview.FILE_NAME).exists()
        method, path, auth = studio.call_args.args
        assert (method, auth.claim_token) == ("GET", "ct-1") and "/projects/p0/" in path

    @pytest.mark.parametrize("answer", [
        lambda *_args, **_named: {},
        K1Error("JOB_NOT_FOUND", "No such deployment"),
        K1Error("NOT_LOGGED_IN", "The claim token is not valid", reason="claim_token"),
        K1Error("STUDIO_UNREACHABLE", "down"),
        K1Error("STUDIO_ERROR", "HTTP 502"),
    ])
    def test_an_unclaimed_preview_or_no_answer_still_counts(self, ask, answer):
        record, _ = ask(answer)
        assert record is not None and token_store.config_file(machine_preview.FILE_NAME).exists()

    def test_the_folder_that_was_claimed_does_not_drop_another_folders_preview(self, tmp_path):
        _remember(tmp_path / "second")
        machine_preview.forget(tmp_path / "first")
        assert machine_preview.pending(STUDIO_URL, tmp_path / "third", now=NOW) is not None
        machine_preview.forget(tmp_path / "second")
        assert machine_preview.pending(STUDIO_URL, tmp_path / "third", now=NOW) is None


async def _deploy(tmp_path, **extra):
    root = _project(tmp_path)
    bundle = tmp_path / "b.tar.gz"
    bundle.write_bytes(b"x")
    patches = _base_patches(bundle)
    patches["kirak.cli.deploy.client.track_progress"] = AsyncMock(return_value=_fake_result())
    patches.update(extra)
    with ExitStack() as stack:
        mocks = {target: stack.enter_context(patch(target, mock)) for target, mock in patches.items()}
        data, problems = await execute_deploy(root)
    return root, mocks, problems


class TestTheDeploy:
    async def test_a_second_folder_without_a_login_is_refused_before_any_upload(self, tmp_path):
        _remember(tmp_path / "elsewhere", expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
        _root, mocks, problems = await _deploy(tmp_path)
        assert [p.code for p in problems] == ["PREVIEW_PENDING"]
        assert CLAIM_URL in problems[0].hint
        mocks["kirak.cli.deploy.client.upload_deploy"].assert_not_called()

    async def test_a_first_preview_is_remembered_and_its_claim_link_logs_this_machine_in(self, tmp_path):
        job = DeployJobResponse(job_id="j1", version_id="", status_url="", project_id="p9", claim_token="t",
                                claim_url=CLAIM_URL, expires_at=IN_AN_HOUR)
        with patch.object(machine_preview, "start_claim_login", lambda url: "WXYZ-2345"):
            root, mocks, _ = await _deploy(tmp_path, **{
                "kirak.cli.deploy.client.upload_deploy": AsyncMock(return_value=job)})
        with patch.object(machine_preview, "studio_request", MagicMock(return_value={})) as asked:
            record = machine_preview.pending(STUDIO_URL, tmp_path / "another", now=NOW)
        assert asked.call_args.args[2].claim_token == "t"
        assert record["project_id"] == "p9" and record["claim_url"] == f"{CLAIM_URL}?device=WXYZ-2345"
        saved = mocks["kirak.cli.deploy.state.save_deploy_state"].call_args[0][1]
        assert saved["claim_url"] == f"{CLAIM_URL}?device=WXYZ-2345"

    async def test_a_login_the_claim_approved_is_used_and_ends_the_machines_preview(self, tmp_path):
        _remember(tmp_path / "elsewhere", expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
        asked = AsyncMock(side_effect=K1Error("SESSION_EXPIRED", "stop here"))
        with patch.object(machine_preview, "finish_claim_login", lambda url, on_request=None: "kirak_token"):
            _root, _mocks, problems = await _deploy(tmp_path, **{"kirak.cli.deploy.client.upload_deploy": asked})
        assert "PREVIEW_PENDING" not in [p.code for p in problems]
        assert asked.call_args.args[3].token == "kirak_token"


class TestTheClaimLogin:
    def test_the_claim_link_carries_the_login_code(self):
        assert machine_preview.with_login(CLAIM_URL, "AB CD") == f"{CLAIM_URL}?device=AB%20CD"
        assert machine_preview.with_login(CLAIM_URL, None) == CLAIM_URL

    def test_start_asks_studio_for_a_login_as_long_as_the_preview_and_keeps_it(self, tmp_path):
        state = device_flow.DeviceFlowState("dc", "WXYZ-2345", "https://studio.example/auth/activate", 3600, 5)
        with patch.object(device_flow, "initiate_device_flow", MagicMock(return_value=state)) as start:
            assert REAL_START(STUDIO_URL) == "WXYZ-2345"
        assert start.call_args.kwargs["purpose"] == "claim"
        assert device_flow.kept_device_code(STUDIO_URL).device_code == "dc"

    def test_a_studio_that_cannot_start_one_still_makes_the_preview(self):
        refused = device_flow.DeviceFlowError("STUDIO_UNREACHABLE", "down")
        with patch.object(device_flow, "initiate_device_flow", MagicMock(side_effect=refused)):
            assert REAL_START(STUDIO_URL) is None

    def test_an_approved_claim_login_is_stored_once(self, tmp_path, monkeypatch):
        device_flow.keep_device_code(device_flow.DeviceFlowState("dc", "WXYZ-2345", "u", 3600, 5), STUDIO_URL)
        monkeypatch.setattr(token_store, "keyring", None)
        answer = httpx.Response(200, json={"access_token": "kirak_abc", "email": "a@example.com"})
        client = httpx.Client(transport=httpx.MockTransport(lambda request: answer))
        monkeypatch.setattr(device_flow.httpx, "Client", lambda: client)

        assert REAL_FINISH(STUDIO_URL) == "kirak_abc"
        assert token_store.get_stored_token(STUDIO_URL) == "kirak_abc"
        assert device_flow.kept_device_code(STUDIO_URL) is None

    def test_a_login_not_approved_yet_stays_kept(self, tmp_path, monkeypatch):
        device_flow.keep_device_code(device_flow.DeviceFlowState("dc", "WXYZ-2345", "u", 3600, 5), STUDIO_URL)
        pending = httpx.Response(400, json={"error": "authorization_pending"})
        client = httpx.Client(transport=httpx.MockTransport(lambda request: pending))
        monkeypatch.setattr(device_flow.httpx, "Client", lambda: client)

        assert REAL_FINISH(STUDIO_URL) is None
        assert device_flow.kept_device_code(STUDIO_URL) is not None

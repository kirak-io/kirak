# SPDX-License-Identifier: Apache-2.0
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from kirak.cli.deploy.client import (
    BearerAuth,
    ClaimTokenAuth,
    DeployJobResponse,
    DeployResult,
    K1JobError,
    STEP_DONE,
    STEP_REUSED,
    STEP_STOPPED,
    track_progress,
)
from kirak.cli.deploy.progress import SPINNER, StepList

_JOB = DeployJobResponse(
    job_id="job_abc",
    version_id="v1",
    status_url="https://studio.kirak.io/api/deploy/jobs/job_abc",
    project_id="proj_abc",
)


def _mock_client(*responses) -> AsyncMock:
    mock = AsyncMock(spec=httpx.AsyncClient)
    mock.aclose = AsyncMock()
    mock.get.side_effect = list(responses)
    return mock


def _resp(state: str, extra: dict | None = None) -> MagicMock:
    payload = {"state": state}
    if extra:
        payload.update(extra)
    body = {"statusCode": 200, "status": "success", "message": "OK", "data": payload}
    r = MagicMock(status_code=200)
    r.json.return_value = body
    return r


def _refusal(status_code: int, code: str, message: str = "") -> MagicMock:
    r = MagicMock(status_code=status_code, headers={})
    r.json.return_value = {"error": code, "message": message, "data": {}}
    return r


@pytest.mark.asyncio
async def test_track_progress_returns_result_on_validated():
    client = _mock_client(
        _resp("validating", {"step": "validating"}),
        _resp("validated", {
            "project_id": "proj_abc",
            "version": "v2",
            "url": "https://myapp.kirak.dev",
        }),
    )
    result = await track_progress(_JOB, _client=client, _sleep=AsyncMock())
    assert isinstance(result, DeployResult)
    assert result.url == "https://myapp.kirak.dev"
    assert result.project_id == "proj_abc"
    assert result.version_id == "v2"


@pytest.mark.asyncio
async def test_track_progress_keeps_the_warnings_of_a_successful_deploy():
    # Studio's warnings (a target's limits, keys it did not keep) and kirak validate's warnings
    client = _mock_client(
        _resp("validated", {
            "url": "https://myapp.kirak.dev",
            "warnings": [{"code": "FREE_TIER_LOCAL_STORAGE", "message": "No disk on the free tier",
                          "details": {"instances": ["files", "media"]}}],
            "problems": [{"severity": "warning", "code": "unused_index", "message": "Unused index",
                          "file": "models/posts.json", "path": "indexes"}],
        }),
    )
    result = await track_progress(_JOB, _client=client, _sleep=AsyncMock())
    by_code = {p.code: p for p in result.warnings}
    assert set(by_code) == {"FREE_TIER_LOCAL_STORAGE", "unused_index"}
    assert all(p.severity == "warning" for p in result.warnings)
    assert by_code["FREE_TIER_LOCAL_STORAGE"].message == "No disk on the free tier: files, media"
    assert by_code["unused_index"].file == "models/posts.json"


@pytest.mark.asyncio
async def test_track_progress_raises_on_rejected():
    client = _mock_client(
        _resp("rejected", {"error": {"code": "VALIDATION_FAILED", "message": "schema error", "details": {}}}),
    )
    with pytest.raises(K1JobError) as exc_info:
        await track_progress(_JOB, _client=client, _sleep=AsyncMock())
    assert exc_info.value.code == "VALIDATION_FAILED"


@pytest.mark.asyncio
async def test_track_progress_raises_on_failed():
    client = _mock_client(
        _resp("failed", {"error": {"code": "INTAKE_FAILED", "message": "worker crash", "details": {}}}),
    )
    with pytest.raises(K1JobError) as exc_info:
        await track_progress(_JOB, _client=client, _sleep=AsyncMock())
    assert exc_info.value.code == "INTAKE_FAILED"


@pytest.mark.asyncio
async def test_track_progress_times_out():
    async def _slow_sleep(s):
        pass

    async def _always_pending(*args, **kwargs):
        r = MagicMock(status_code=200)
        r.json.return_value = {"data": {"state": "queued"}}
        return r

    client = AsyncMock(spec=httpx.AsyncClient)
    client.aclose = AsyncMock()
    client.get = _always_pending

    with patch("kirak.cli.deploy.client._JOB_TIMEOUT", 0.001):
        with pytest.raises(K1JobError) as exc_info:
            await track_progress(_JOB, _client=client, _sleep=_slow_sleep)
    assert exc_info.value.code == "JOB_TIMEOUT"
    # kirak logs --deploy reads the job endpoint the deploy polls, so it follows a job still running
    assert f"kirak logs --deploy {_JOB.job_id} --follow" in str(exc_info.value)


@pytest.mark.asyncio
async def test_track_progress_calls_progress_callback():
    steps_seen = []

    def callback(label: str, fraction: float) -> None:
        steps_seen.append((label, fraction))

    client = _mock_client(
        _resp("validating", {"step": "validating"}),
        _resp("validating", {"step": "validating"}),
        _resp("validating", {"step": "migration"}),
        _resp("validating", {"step": "deploying"}),
        _resp("validating", {"step": "deploying"}),
        _resp("validated", {"project_id": "p", "version": "v1", "url": "https://x.kirak.dev"}),
    )
    await track_progress(_JOB, _client=client, _sleep=AsyncMock(), progress_callback=callback)
    steps = [step for step, _ in steps_seen]
    assert steps == ["extracting", "checking", "validating", "migration", "keys", "saving", "deploying", STEP_DONE]


def _events(*responses, job=_JOB):
    """track_progress over `responses`: (the steps it reported, its result or the error it raised)."""
    import asyncio

    seen = []

    async def run():
        return await track_progress(job, _client=_mock_client(*responses), _sleep=AsyncMock(),
                                    progress_callback=lambda step, _fraction: seen.append(step))

    try:
        return seen, asyncio.run(run())
    except K1JobError as exc:
        return seen, exc


_REUSED_JOB = DeployJobResponse(job_id="job_abc", version_id="", status_url=_JOB.status_url, project_id="proj_abc",
                                existing_job=True)
_LIVE = {"project_id": "p", "version": "3", "url": "https://x.kirak.dev"}


def test_a_reused_job_still_running_says_so_before_its_steps():
    seen, result = _events(_resp("validating", {"step": "migration"}), _resp("validated", _LIVE), job=_REUSED_JOB)

    assert seen == [STEP_REUSED, "extracting", "checking", "validating", "migration", STEP_DONE]
    assert result.unchanged is False


def test_a_reused_job_that_already_finished_is_unchanged_with_no_steps():
    seen, result = _events(_resp("validated", {**_LIVE, "step": "deploying"}), job=_REUSED_JOB)

    assert seen == [] and result.unchanged is True


def test_a_new_job_that_finishes_at_the_first_poll_is_not_unchanged():
    seen, result = _events(_resp("validated", _LIVE))

    assert seen == [STEP_DONE] and result.unchanged is False


def test_a_failed_job_stops_the_step_list():
    seen, exc = _events(_resp("validating", {"step": "checking"}),
                        _resp("failed", {"error": {"code": "INTAKE_FAILED", "message": "crash"}}))

    assert isinstance(exc, K1JobError) and seen == ["extracting", "checking", STEP_STOPPED]


# ---- the step list the CLI shows (7.3)

def test_off_a_terminal_each_row_is_one_plain_line_and_only_the_total_time(capsys):
    times = iter([100.0, 141.0])
    steps = StepList(live=False, clock=lambda: next(times))
    for step in ["extracting", "checking", "validating", "migration", "keys", "saving", "deploying", STEP_DONE]:
        steps(step, 0.0)

    assert capsys.readouterr().err.splitlines() == [
        "Uploading your project...", "Checking your configuration...", "Checking database changes...",
        "Saving the new version...", "Starting your app...", "Done in 41s."]


def test_off_a_terminal_a_reused_job_says_it_follows_that_deploy(capsys):
    steps = StepList(live=False)
    steps(STEP_REUSED, 0.0)
    steps("extracting", 0.0)

    assert capsys.readouterr().err.splitlines() == [
        "These files are already deploying; following that deploy.", "Uploading your project..."]


def test_a_stop_off_a_terminal_prints_nothing_more(capsys):
    steps = StepList(live=False)
    steps("extracting", 0.0)
    steps(STEP_STOPPED, 1.0)

    assert capsys.readouterr().err.splitlines() == ["Uploading your project..."]


def test_the_total_time_of_a_long_deploy_has_minutes():
    times = iter([0.0, 125.0])
    steps = StepList(live=False, clock=lambda: next(times))
    steps("extracting", 0.0)

    assert steps.total() == "2m 05s"


def test_in_a_terminal_the_list_spins_ascii_then_marks_each_row_ok():
    import io
    from rich.console import Console

    stream = io.StringIO()
    steps = StepList(live=True, console=Console(file=stream, force_terminal=True, color_system=None, width=80))
    steps("extracting", 0.0)
    running = steps.rows()
    steps("checking", 0.0)
    steps(STEP_DONE, 1.0)

    assert running[-1][0] in SPINNER and running[-1][1] == "Uploading your project"
    assert [(label, text) for label, text, _style in steps.rows()] == [
        ("ok", "Uploading your project"), ("ok", "Checking your configuration")]
    text = stream.getvalue()
    assert "Done in" in text and "ok     Checking your configuration" in text
    assert all(ord(char) < 128 for char in text), "the spinner and the rows are ASCII"


def test_in_a_terminal_a_stop_leaves_the_unfinished_row_unmarked():
    import io
    from rich.console import Console

    steps = StepList(live=True, console=Console(file=io.StringIO(), force_terminal=True, color_system=None, width=80))
    steps("extracting", 0.0)
    steps("checking", 0.0)
    steps(STEP_STOPPED, 1.0)

    assert [(label, text) for label, text, _style in steps.rows()] == [
        ("ok", "Uploading your project"), ("", "Checking your configuration")]


@pytest.mark.asyncio
async def test_track_progress_parses_claim_url():
    client = _mock_client(
        _resp("validated", {
            "project_id": "proj_abc",
            "version": "v1",
            "url": "https://preview.kirak.dev",
            "claim_url": "https://studio.kirak.io/claim/proj_abc",
            "restricted": "custom_python_blocked",
            "expires_at": "2026-10-22T19:00:00Z",
        }),
    )
    result = await track_progress(_JOB, _client=client, _sleep=AsyncMock())
    assert result.claim_url == "https://studio.kirak.io/claim/proj_abc"
    assert result.restricted == "custom_python_blocked"
    assert result.expires_at == "2026-10-22T19:00:00Z"


@pytest.mark.asyncio
async def test_track_progress_keeps_the_deployment_studio_names():
    deployment = {"id": "i1", "name": "production", "target": "edge", "size": None, "url": "https://myapp.kirak.dev"}
    client = _mock_client(
        _resp("validated", {
            "project_id": "proj_abc",
            "version": "v1",
            "url": "https://myapp.kirak.dev",
            "deployment": deployment,
        }),
    )
    result = await track_progress(_JOB, _client=client, _sleep=AsyncMock())
    assert result.deployment == deployment


@pytest.mark.asyncio
async def test_a_connection_that_stays_lost_says_the_deploy_may_still_be_running():
    client = AsyncMock(spec=httpx.AsyncClient)
    client.aclose = AsyncMock()
    client.get.side_effect = httpx.ConnectError("connection refused")
    with pytest.raises(K1JobError) as exc_info:
        await track_progress(_JOB, _client=client, _sleep=AsyncMock())
    assert exc_info.value.code == "POLL_FAILED"
    assert client.get.call_count > 1
    message = str(exc_info.value)
    assert "may still be running" in message
    assert "kirak logs --deploy job_abc --follow" in message
    assert "failed" not in message.lower()
    assert "nothing was deployed" not in message.lower()


@pytest.mark.asyncio
async def test_a_dropped_connection_that_comes_back_keeps_polling():
    client = _mock_client(
        _resp("validating", {"step": "validating"}),
        httpx.ConnectError("connection reset"),
        httpx.ReadTimeout("read timed out"),
        _resp("validated", {"project_id": "proj_abc", "version": "v2", "url": "https://myapp.kirak.dev"}),
    )
    result = await track_progress(_JOB, _client=client, _sleep=AsyncMock())
    assert result.url == "https://myapp.kirak.dev"


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [httpx.ConnectTimeout("connect timed out"),
                                 httpx.RemoteProtocolError("server disconnected"),
                                 httpx.PoolTimeout("pool timed out"),
                                 httpx.ProxyError("proxy refused")])
async def test_every_transport_error_while_polling_is_retried(exc):
    client = _mock_client(exc, _resp("validated", {"url": "https://myapp.kirak.dev"}))
    result = await track_progress(_JOB, _client=client, _sleep=AsyncMock())
    assert result.url == "https://myapp.kirak.dev"


@pytest.mark.asyncio
@pytest.mark.parametrize("job, waits", [(_JOB, [2, 3, 4.5, 5, 5]), (_REUSED_JOB, [0, 2, 3, 4.5, 5, 5])])
async def test_polls_wait_up_to_5_seconds_and_a_reused_job_is_polled_at_once(job, waits):
    running = [_resp("validating", {"step": "validating"}) for _ in waits[1:]]
    client = _mock_client(*running, _resp("validated", _LIVE))
    sleep = AsyncMock()
    await track_progress(job, _client=client, _sleep=sleep)
    assert [call.args[0] for call in sleep.await_args_list] == waits
    assert {call.kwargs["timeout"] for call in client.get.await_args_list} == {10}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [httpx.ConnectError("connection refused"), httpx.Response(502, text="Bad Gateway")])
async def test_ten_failed_polls_in_a_row_are_poll_failed_and_nine_are_not(failure):
    client = _mock_client(*[failure] * 9, _resp("validating"), *[failure] * 9, _resp("validated", _LIVE))
    result = await track_progress(_JOB, _client=client, _sleep=AsyncMock())
    assert result.url == _LIVE["url"]

    client = _mock_client(*[failure] * 10)
    with pytest.raises(K1JobError) as exc_info:
        await track_progress(_JOB, _client=client, _sleep=AsyncMock())
    assert exc_info.value.code == "POLL_FAILED"
    assert client.get.await_count == 10


@pytest.mark.asyncio
async def test_a_transport_error_that_persists_while_polling_is_poll_failed():
    client = AsyncMock(spec=httpx.AsyncClient)
    client.aclose = AsyncMock()
    client.get.side_effect = httpx.RemoteProtocolError("server disconnected")
    with pytest.raises(K1JobError) as exc_info:
        await track_progress(_JOB, _client=client, _sleep=AsyncMock())
    assert exc_info.value.code == "POLL_FAILED"
    assert "may still be running" in str(exc_info.value)


@pytest.mark.asyncio
async def test_a_revoked_login_while_polling_stops_with_session_expired(monkeypatch):
    monkeypatch.delenv("KIRAK_API_KEY", raising=False)
    client = _mock_client(_refusal(401, "NOT_LOGGED_IN", "Not logged in"))
    with pytest.raises(K1JobError) as exc_info:
        await track_progress(_JOB, auth=BearerAuth("old"), _client=client, _sleep=AsyncMock())
    assert exc_info.value.code == "SESSION_EXPIRED"
    assert client.get.call_count == 1


@pytest.mark.asyncio
async def test_a_claimed_preview_while_polling_stops_with_studios_code():
    client = _mock_client(_refusal(401, "NOT_LOGGED_IN", "Invalid claim token"))
    with pytest.raises(K1JobError) as exc_info:
        await track_progress(_JOB, auth=ClaimTokenAuth("ct"), _client=client, _sleep=AsyncMock())
    assert exc_info.value.code == "NOT_LOGGED_IN"
    assert str(exc_info.value) == "Invalid claim token"


@pytest.mark.asyncio
async def test_a_403_while_polling_stops_with_studios_code():
    client = _mock_client(_refusal(403, "NOT_ALLOWED", "Not your project"))
    with pytest.raises(K1JobError) as exc_info:
        await track_progress(_JOB, auth=BearerAuth("tok"), _client=client, _sleep=AsyncMock())
    assert exc_info.value.code == "NOT_ALLOWED"
    assert str(exc_info.value) == "Not your project"


@pytest.mark.asyncio
async def test_a_job_not_found_while_polling_stops_with_studios_message():
    client = _mock_client(_refusal(404, "JOB_NOT_FOUND", "No such deploy job"))
    with pytest.raises(K1JobError) as exc_info:
        await track_progress(_JOB, auth=BearerAuth("tok"), _client=client, _sleep=AsyncMock())
    assert exc_info.value.code == "JOB_NOT_FOUND"
    assert str(exc_info.value) == "No such deploy job"
    assert client.get.call_count == 1


@pytest.mark.asyncio
async def test_a_job_not_found_on_a_preview_says_the_preview_expired():
    client = _mock_client(_refusal(404, "JOB_NOT_FOUND", "No such deploy job"))
    with pytest.raises(K1JobError) as exc_info:
        await track_progress(_JOB, auth=ClaimTokenAuth("ct"), _client=client, _sleep=AsyncMock())
    assert exc_info.value.code == "JOB_NOT_FOUND"
    assert "preview expired" in str(exc_info.value)


@pytest.mark.asyncio
async def test_a_proxys_502_without_a_studio_code_keeps_polling():
    proxy = MagicMock(status_code=502, headers={})
    proxy.json.side_effect = ValueError("not JSON")
    client = _mock_client(proxy, _resp("validated", {"url": "https://myapp.kirak.dev"}))
    result = await track_progress(_JOB, _client=client, _sleep=AsyncMock())
    assert result.url == "https://myapp.kirak.dev"


def test_a_deploy_run_again_after_a_stop_starts_its_list_afresh():
    steps = StepList(live=False)
    steps("extracting", 0.0)
    steps("checking", 0.0)
    steps(STEP_STOPPED, 1.0)
    steps("extracting", 0.0)

    assert [text for _label, text, _style in steps.rows()] == ["Uploading your project"]


# ---- Studio's step times and the hosting sub-step

STEPS = [{"name": "extracting", "started_at": "2027-01-15T08:00:00Z", "finished_at": "2027-01-15T08:00:02Z"},
         {"name": "checking", "started_at": "2027-01-15T08:00:02Z", "finished_at": "2027-01-15T08:00:03Z"},
         {"name": "validating", "started_at": "2027-01-15T08:00:03Z", "finished_at": "2027-01-15T08:00:07Z"},
         {"name": "deploying", "started_at": "2027-01-15T08:00:07Z", "finished_at": None}]


def test_a_finished_row_shows_studio_s_time_for_its_steps():
    steps = StepList(live=False)
    steps("extracting", 0.0)
    steps("checking", 0.0)
    steps("deploying", 0.0)
    steps.status({"step": "deploying", "steps": STEPS})

    assert [(label, text) for label, text, _style in steps.rows()][:2] == [
        ("ok", "Uploading your project  2s"), ("ok", "Checking your configuration  5s")]


def test_starting_your_app_names_what_the_hand_off_is_doing():
    steps = StepList(live=False)
    steps("deploying", 0.0)
    steps.status({"step": "deploying", "sub_step": "building", "steps": STEPS})

    assert steps.rows()[-1][1] == "Starting your app (building the image)"


def test_off_a_terminal_each_new_sub_step_is_one_line(capsys):
    steps = StepList(live=False)
    steps("deploying", 0.0)
    steps.status({"step": "deploying", "sub_step": "building"})
    steps.status({"step": "deploying", "sub_step": "building"})
    steps.status({"step": "deploying", "sub_step": "starting"})

    assert capsys.readouterr().err.splitlines() == [
        "Starting your app...", "  building the image...", "  starting the app..."]



def test_the_running_row_says_when_studio_retries_the_job():
    """Studio re-runs a job that failed on its side (`retrying`); the list must not look stuck."""
    steps = StepList(live=False)
    steps("checking", 0.0)
    steps.status({"step": "checking", "retrying": True})

    assert steps.rows()[-1][1] == "Checking your configuration (retrying)"

    steps.status({"step": "checking", "retrying": False})
    assert steps.rows()[-1][1] == "Checking your configuration"


def test_off_a_terminal_a_retry_is_one_line(capsys):
    steps = StepList(live=False)
    steps("checking", 0.0)
    steps.status({"step": "checking", "retrying": True})
    steps.status({"step": "checking", "retrying": True})

    assert capsys.readouterr().err.splitlines() == ["Checking your configuration...", "  Studio is retrying the job..."]

@pytest.mark.asyncio
async def test_track_progress_hands_each_status_to_on_status():
    seen = []
    client = _mock_client(_resp("validating", {"step": "deploying", "sub_step": "building"}),
                          _resp("validated", {"project_id": "p", "version": "1", "url": "https://x.kirak.dev"}))
    await track_progress(_JOB, _client=client, _sleep=AsyncMock(), on_status=seen.append)
    assert [answer.get("sub_step") for answer in seen] == ["building", None]

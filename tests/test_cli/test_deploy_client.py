# SPDX-License-Identifier: Apache-2.0
import errno
import socket
import ssl
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from kirak.cli.deploy.client import (
    BearerAuth,
    ClaimTokenAuth,
    DeployJobResponse,
    K1Error,
    K1JobError,
    SESSION_EXPIRED,
    fetch_options,
    network_cause,
    track_progress,
    upload_deploy,
)


def _bundle(tmp_path: Path) -> Path:
    p = tmp_path / "bundle.tar.gz"
    p.write_bytes(b"fake tarball content")
    return p


def _mock_client(status_code: int, body: dict) -> AsyncMock:
    mock = AsyncMock(spec=httpx.AsyncClient)
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = body
    response.headers = {}
    mock.post.return_value = response
    mock.aclose = AsyncMock()
    return mock


_202_BODY = {
    "statusCode": 202,
    "status": "success",
    "message": "OK",
    "data": {
        "job_id": "job_abc123",
        "project_id": "proj_abc",
        "reused": False,
    },
}


@pytest.mark.asyncio
async def test_upload_deploy_success(tmp_path):
    bundle = _bundle(tmp_path)
    client = _mock_client(202, _202_BODY)
    result = await upload_deploy("proj_abc", bundle, None, BearerAuth("tok"), _client=client)
    assert isinstance(result, DeployJobResponse)
    assert result.job_id == "job_abc123"
    assert result.project_id == "proj_abc"


@pytest.mark.asyncio
async def test_upload_deploy_sends_bearer_auth(tmp_path):
    bundle = _bundle(tmp_path)
    client = _mock_client(202, _202_BODY)
    await upload_deploy("proj_abc", bundle, None, BearerAuth("mytoken"), _client=client)
    call_kwargs = client.post.call_args
    headers = call_kwargs.kwargs.get("headers") or call_kwargs[1].get("headers", {})
    assert headers.get("Authorization") == "Bearer mytoken"


@pytest.mark.asyncio
async def test_upload_deploy_sends_claim_token_auth(tmp_path):
    bundle = _bundle(tmp_path)
    client = _mock_client(202, _202_BODY)
    await upload_deploy("proj_abc", bundle, "hash_abc", ClaimTokenAuth("ct_xyz"), _client=client)
    call_kwargs = client.post.call_args
    headers = call_kwargs.kwargs.get("headers") or call_kwargs[1].get("headers", {})
    assert headers.get("X-Kirak-Claim-Token") == "ct_xyz"


@pytest.mark.asyncio
async def test_upload_deploy_uses_fixed_path(tmp_path):
    bundle = _bundle(tmp_path)
    client = _mock_client(202, _202_BODY)
    await upload_deploy(None, bundle, None, BearerAuth("tok"), _client=client)
    url = client.post.call_args[0][0]
    assert url.endswith("/api/deploy")


@pytest.mark.asyncio
async def test_a_refused_login_token_says_the_session_expired(tmp_path, monkeypatch):
    monkeypatch.delenv("KIRAK_API_KEY", raising=False)
    bundle = _bundle(tmp_path)
    client = _mock_client(401, {"error": "NOT_LOGGED_IN", "message": "not auth", "data": {}})
    with pytest.raises(K1Error) as exc_info:
        await upload_deploy("proj_abc", bundle, None, BearerAuth("old"), _client=client)
    assert exc_info.value.code == "SESSION_EXPIRED"
    assert str(exc_info.value) == "Session expired. Run `kirak login` to re-authenticate."


@pytest.mark.asyncio
async def test_a_refused_api_key_names_kirak_api_key(tmp_path, monkeypatch):
    monkeypatch.setenv("KIRAK_API_KEY", "kirak_revoked")
    bundle = _bundle(tmp_path)
    client = _mock_client(401, {"error": "NOT_LOGGED_IN", "message": "not auth", "data": {}})
    with pytest.raises(K1Error) as exc_info:
        await upload_deploy("proj_abc", bundle, None, BearerAuth("kirak_revoked"), _client=client)
    assert exc_info.value.code == "SESSION_EXPIRED"
    assert str(exc_info.value).startswith("KIRAK_API_KEY was refused")


@pytest.mark.asyncio
async def test_a_refused_claim_token_keeps_not_logged_in(tmp_path):
    bundle = _bundle(tmp_path)
    client = _mock_client(401, {"error": "NOT_LOGGED_IN", "message": "not auth", "data": {}})
    with pytest.raises(K1Error) as exc_info:
        await upload_deploy("proj_abc", bundle, None, ClaimTokenAuth("claim"), _client=client)
    assert exc_info.value.code == "NOT_LOGGED_IN"


@pytest.mark.asyncio
async def test_rate_limited_keeps_its_code_and_wait(tmp_path):
    """Studio sends the wait both as Retry-After and in its error data."""
    bundle = _bundle(tmp_path)
    client = _mock_client(429, {"error": "RATE_LIMITED", "message": "Too many deploys from this address",
                                "data": {"retry_after": 1200}})
    client.post.return_value.headers = {"Retry-After": "1200"}
    with pytest.raises(K1Error) as exc_info:
        await upload_deploy(None, bundle, "hash", None, _client=client)
    assert exc_info.value.code == "RATE_LIMITED"
    assert str(exc_info.value) == "Too many deploys from this address. Try again in 20 min."
    assert exc_info.value.extra == {"retry_after": 1200}


@pytest.mark.asyncio
async def test_upload_deploy_raises_studio_ahead(tmp_path):
    bundle = _bundle(tmp_path)
    client = _mock_client(409, {
        "error": "STUDIO_AHEAD",
        "message": "studio is ahead",
        "data": {
            "commit_sha": "a" * 40,
            "pr_url": "https://github.com/x/y/pull/1",
        },
    })
    with pytest.raises(K1Error) as exc_info:
        await upload_deploy("proj_abc", bundle, None, BearerAuth("tok"), _client=client)
    assert exc_info.value.code == "STUDIO_AHEAD"
    assert exc_info.value.extra.get("commit_sha") == "a" * 40


@pytest.mark.asyncio
async def test_upload_deploy_raises_deploy_ahead(tmp_path):
    bundle = _bundle(tmp_path)
    client = _mock_client(409, {"error": "DEPLOY_AHEAD", "message": "deploy ahead", "data": {}})
    with pytest.raises(K1Error) as exc_info:
        await upload_deploy("proj_abc", bundle, None, BearerAuth("tok"), _client=client)
    assert exc_info.value.code == "DEPLOY_AHEAD"


@pytest.mark.asyncio
async def test_upload_deploy_retry_on_502(tmp_path):
    bundle = _bundle(tmp_path)
    client = AsyncMock(spec=httpx.AsyncClient)
    client.aclose = AsyncMock()
    responses = [
        MagicMock(status_code=502, json=lambda: {}, headers={}),
        MagicMock(status_code=202, json=lambda: _202_BODY, headers={}),
    ]
    client.post.side_effect = responses
    with patch("asyncio.sleep", new_callable=AsyncMock):
        result = await upload_deploy("proj_abc", bundle, None, BearerAuth("tok"), _client=client)
    assert result.job_id == "job_abc123"
    assert client.post.call_count == 2


@pytest.mark.asyncio
async def test_studios_own_503_is_not_retried_and_keeps_its_reason(tmp_path):
    """A 503 carrying Studio's error code is a refusal (no base_url, toolchain down), not a proxy blip."""
    bundle = _bundle(tmp_path)
    client = _mock_client(503, {"error": "STUDIO_UNAVAILABLE",
                                "message": "This Studio has no base_url, so it cannot give a claim link"})
    with patch("asyncio.sleep", new_callable=AsyncMock), pytest.raises(K1Error) as exc_info:
        await upload_deploy(None, bundle, "hash", None, _client=client)
    assert exc_info.value.code == "STUDIO_UNAVAILABLE"
    assert str(exc_info.value) == "This Studio has no base_url, so it cannot give a claim link"
    assert client.post.call_count == 1


@pytest.mark.asyncio
async def test_a_proxys_503_without_a_studio_code_is_still_retried(tmp_path):
    bundle = _bundle(tmp_path)
    client = AsyncMock(spec=httpx.AsyncClient)
    client.aclose = AsyncMock()
    proxy = MagicMock(status_code=503, headers={})
    proxy.json.side_effect = ValueError("not JSON")
    client.post.side_effect = [proxy, MagicMock(status_code=202, json=lambda: _202_BODY, headers={})]
    with patch("asyncio.sleep", new_callable=AsyncMock):
        result = await upload_deploy("proj_abc", bundle, None, BearerAuth("tok"), _client=client)
    assert result.job_id == "job_abc123"
    assert client.post.call_count == 2


@pytest.mark.asyncio
async def test_a_failed_job_whose_details_hold_message_and_code_is_reported(tmp_path):
    """Studio's error details may carry their own message/code keys; they must not clash."""
    client = AsyncMock(spec=httpx.AsyncClient)
    response = MagicMock(status_code=200)
    response.json.return_value = {"data": {"state": "failed", "version": 3, "error": {
        "code": "DEPLOY_FAILED", "message": "Version 3 is saved but did not go live",
        "details": {"message": "inner", "code": "INNER", "reason": "BadRequest"}}}}
    client.get.return_value = response
    job = DeployJobResponse(job_id="1", version_id="3", status_url="http://s/jobs/1", project_id="p")

    async def no_sleep(_):
        return None

    with pytest.raises(K1JobError) as exc_info:
        await track_progress(job, auth=BearerAuth("tok"), _client=client, _sleep=no_sleep)
    assert exc_info.value.code == "DEPLOY_FAILED"
    assert str(exc_info.value) == "Version 3 is saved but did not go live"
    assert exc_info.value.extra == {"message": "inner", "code": "INNER", "reason": "BadRequest", "saved_version": "3"}


@pytest.mark.asyncio
async def test_the_saved_version_is_reported_as_soon_as_the_job_has_it():
    client = AsyncMock(spec=httpx.AsyncClient)
    payloads = [{"state": "validating", "step": "validating"},
                {"state": "validating", "step": "deploying", "version": 14},
                {"state": "validating", "step": "deploying", "version": 14},
                {"state": "validated", "version": 14, "url": "https://a.kirak.dev"}]
    client.get.side_effect = [MagicMock(status_code=200, json=MagicMock(return_value={"data": p})) for p in payloads]
    job = DeployJobResponse(job_id="1", version_id="", status_url="http://s/jobs/1", project_id="p")
    seen = []

    async def no_sleep(_):
        return None

    await track_progress(job, auth=BearerAuth("tok"), _client=client, _sleep=no_sleep, on_version=seen.append)
    assert seen == ["14"]


@pytest.mark.asyncio
async def test_the_tables_and_columns_the_deploy_was_told_to_drop_come_back_in_the_result():
    client = AsyncMock(spec=httpx.AsyncClient)
    done = {"state": "validated", "version": 5, "url": "https://a.kirak.dev",
            "accepted_data_loss": ["column posts.summary", "table drafts"]}
    client.get.side_effect = [MagicMock(status_code=200, json=MagicMock(return_value={"data": done}))]
    job = DeployJobResponse(job_id="1", version_id="", status_url="http://s/jobs/1", project_id="p")

    async def no_sleep(_):
        return None

    result = await track_progress(job, auth=BearerAuth("tok"), _client=client, _sleep=no_sleep)
    assert result.accepted_data_loss == ["column posts.summary", "table drafts"]


@pytest.mark.asyncio
async def test_a_deploy_that_dropped_nothing_has_an_empty_list():
    client = AsyncMock(spec=httpx.AsyncClient)
    client.get.side_effect = [MagicMock(status_code=200, json=MagicMock(return_value={"data": {"state": "validated", "version": 5}}))]
    job = DeployJobResponse(job_id="1", version_id="", status_url="http://s/jobs/1", project_id="p")

    async def no_sleep(_):
        return None

    result = await track_progress(job, auth=BearerAuth("tok"), _client=client, _sleep=no_sleep)
    assert result.accepted_data_loss == []


def _sent_fields(client) -> dict:
    parts = client.post.call_args.kwargs["files"]
    return {name: value[1] for name, value in parts if name != "bundle"}


@pytest.mark.asyncio
async def test_upload_deploy_sends_where_it_should_run_when_asked(tmp_path):
    client = _mock_client(202, _202_BODY)

    await upload_deploy(None, _bundle(tmp_path), None, BearerAuth("tok"), host="vps", size="cx23", _client=client)

    assert _sent_fields(client) == {"target": b"vps", "size": b"cx23"}


@pytest.mark.asyncio
async def test_upload_deploy_sends_no_target_or_size_when_none_was_asked(tmp_path):
    client = _mock_client(202, _202_BODY)

    await upload_deploy(None, _bundle(tmp_path), None, BearerAuth("tok"), _client=client)

    assert _sent_fields(client) == {}


_OPTIONS_BODY = {"statusCode": 200, "status": "success", "message": "OK",
                 "data": {"targets": [{"target": "workers"}], "dedicated": {"target": "vps", "sizes": []}}}


@pytest.mark.asyncio
async def test_fetch_options_asks_studio_as_the_logged_in_user():
    client = _mock_client(200, _OPTIONS_BODY)
    client.get.return_value = client.post.return_value

    options = await fetch_options(BearerAuth("mytoken"), studio_url="https://studio.test", _client=client)

    assert options == _OPTIONS_BODY["data"]
    assert client.get.call_args.args == ("https://studio.test/api/deploy/options",)
    assert client.get.call_args.kwargs["headers"] == {"Authorization": "Bearer mytoken"}


@pytest.mark.asyncio
async def test_fetch_options_asks_for_the_sizes_of_a_cloud_naming_the_project_and_no_credentials():
    client = _mock_client(200, _OPTIONS_BODY)
    client.get.return_value = client.post.return_value

    await fetch_options(BearerAuth("mytoken"), "azure", None, "p1", _client=client)

    assert client.get.call_args.kwargs["params"] == {"cloud": "azure", "project_id": "p1"}


@pytest.mark.asyncio
async def test_fetch_options_with_an_expired_login_says_so():
    client = _mock_client(401, {"error": "NOT_LOGGED_IN", "message": "Log in"})
    client.get.return_value = client.post.return_value

    with pytest.raises(K1Error) as raised:
        await fetch_options(BearerAuth("old"), _client=client)

    assert raised.value.code == SESSION_EXPIRED


@pytest.mark.asyncio
async def test_upload_deploy_sends_the_cloud_and_region_of_an_instance_in_your_own_cloud(tmp_path):
    client = _mock_client(202, _202_BODY)

    await upload_deploy(None, _bundle(tmp_path), None, BearerAuth("tok"), host="byoc", size="t3.small", cloud="aws",
                        region="eu-west-1", _client=client)

    sent = _sent_fields(client)
    assert (sent["target"], sent["size"], sent["cloud"], sent["region"]) == (b"byoc", b"t3.small", b"aws", b"eu-west-1")
    assert "hosting_credentials" not in sent


@pytest.mark.asyncio
async def test_upload_deploy_sends_none_of_it_when_it_was_not_asked(tmp_path):
    client = _mock_client(202, _202_BODY)

    await upload_deploy(None, _bundle(tmp_path), None, BearerAuth("tok"), host="workers", _client=client)

    assert set(_sent_fields(client)) == {"target"}


_TRANSPORT_ERRORS = [httpx.ConnectTimeout("connect timed out"), httpx.RemoteProtocolError("server disconnected"),
                     httpx.PoolTimeout("pool timed out"), httpx.ProxyError("proxy refused")]


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", _TRANSPORT_ERRORS)
async def test_a_transport_error_at_the_options_call_says_studio_cannot_be_reached(exc):
    client = AsyncMock(spec=httpx.AsyncClient)
    client.get.side_effect = exc

    with pytest.raises(K1Error) as raised:
        await fetch_options(BearerAuth("tok"), _client=client)

    assert raised.value.code == "STUDIO_UNREACHABLE"
    # Not "nothing was deployed": `kirak deploy --options` only lists, it never deploys
    assert str(raised.value).startswith("Studio cannot be reached (")


def _from(outer: Exception, cause: BaseException) -> Exception:
    """httpx raises its error from httpcore's, which is raised from the socket's OSError."""
    middle = RuntimeError("httpcore")
    middle.__cause__ = cause
    outer.__cause__ = middle
    return outer


# The OS's own text ("[WinError 10061] ...", "[Errno 11001] getaddrinfo failed") differs by OS and language
_CAUSES = [
    (_from(httpx.ConnectError("[WinError 10061] No connection could be made"),
           ConnectionRefusedError(errno.ECONNREFUSED, "No connection could be made")),
     "Studio cannot be reached (the connection was refused)"),
    (_from(httpx.ConnectError("[Errno 11001] getaddrinfo failed"), socket.gaierror(11001, "getaddrinfo failed")),
     "Studio cannot be reached (the host name could not be resolved (DNS))"),
    (_from(httpx.ConnectError("[WinError 10054] An existing connection was forcibly closed"),
           ConnectionResetError(errno.ECONNRESET, "An existing connection was forcibly closed")),
     "Studio cannot be reached (the connection was reset)"),
    (httpx.ConnectTimeout("timed out"), "Studio cannot be reached (the connection timed out)"),
    (_from(httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed"),
           ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")),
     "Studio cannot be reached (its certificate could not be verified)"),
    (_from(httpx.ConnectError("[SSL: WRONG_VERSION_NUMBER] wrong version number"),
           ssl.SSLError(1, "[SSL: WRONG_VERSION_NUMBER] wrong version number")),
     "Studio cannot be reached (a TLS error)"),
    (_from(httpx.ConnectError("[Errno 101] Network is unreachable"), OSError(101, "Network is unreachable")),
     "Studio cannot be reached (a network error (ConnectError))"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("exc, message", _CAUSES)
async def test_studio_unreachable_names_the_cause_in_plain_words(exc, message):
    client = AsyncMock(spec=httpx.AsyncClient)
    client.get.side_effect = exc

    with pytest.raises(K1Error) as raised:
        await fetch_options(BearerAuth("tok"), _client=client)

    assert raised.value.code == "STUDIO_UNREACHABLE"
    assert str(raised.value) == message


def test_a_plain_oserror_errno_is_read_on_every_os():
    """OSError picks its subclass from errno (ECONNREFUSED on Linux and macOS, winerror 10061 on Windows)."""
    assert network_cause(OSError(errno.ECONNREFUSED, "refused")) == "the connection was refused"
    assert network_cause(socket.timeout("timed out")) == "the connection timed out"


@pytest.mark.asyncio
async def test_the_upload_names_the_cause_not_the_os_text(tmp_path):
    client = AsyncMock(spec=httpx.AsyncClient)
    client.post.side_effect = _CAUSES[0][0]

    with patch("asyncio.sleep", new_callable=AsyncMock), pytest.raises(K1Error) as raised:
        await upload_deploy("proj_abc", _bundle(tmp_path), None, BearerAuth("tok"), _client=client)

    assert str(raised.value) == ("Studio cannot be reached; nothing was deployed "
                                 "(upload failed 3 times: the connection was refused)")


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", _TRANSPORT_ERRORS)
async def test_a_transport_error_at_the_upload_is_retried_then_studio_unreachable(tmp_path, exc):
    client = AsyncMock(spec=httpx.AsyncClient)
    client.post.side_effect = exc

    with patch("asyncio.sleep", new_callable=AsyncMock), pytest.raises(K1Error) as raised:
        await upload_deploy("proj_abc", _bundle(tmp_path), None, BearerAuth("tok"), _client=client)

    assert raised.value.code == "STUDIO_UNREACHABLE"
    assert str(raised.value).startswith("Studio cannot be reached; nothing was deployed")
    assert client.post.call_count == 3


@pytest.mark.asyncio
async def test_a_transport_error_at_the_upload_that_recovers_uploads(tmp_path):
    client = AsyncMock(spec=httpx.AsyncClient)
    client.post.side_effect = [httpx.ConnectTimeout("connect timed out"),
                               MagicMock(status_code=202, json=lambda: _202_BODY, headers={})]

    with patch("asyncio.sleep", new_callable=AsyncMock):
        result = await upload_deploy("proj_abc", _bundle(tmp_path), None, BearerAuth("tok"), _client=client)

    assert result.job_id == "job_abc123"


# ---- instances (W5-A1)

@pytest.mark.asyncio
async def test_upload_names_the_instance_it_deploys(tmp_path):
    client = _mock_client(202, _202_BODY)
    await upload_deploy("proj_abc", _bundle(tmp_path), None, BearerAuth("tok"), instance_id="inst-1", _client=client)
    parts = dict((name, value) for name, value in client.post.call_args.kwargs["files"])
    assert parts["instance_id"][1] == b"inst-1"


@pytest.mark.asyncio
async def test_upload_without_an_instance_sends_none(tmp_path):
    client = _mock_client(202, _202_BODY)
    await upload_deploy("proj_abc", _bundle(tmp_path), None, BearerAuth("tok"), _client=client)
    assert "instance_id" not in [name for name, _ in client.post.call_args.kwargs["files"]]


@pytest.mark.asyncio
async def test_fetch_instances_reads_the_projects_list():
    from kirak.cli.deploy.client import fetch_instances

    listed = {"project_id": "p", "instances": [{"id": "i", "name": "production"}], "project_json": "{}\n"}
    client = AsyncMock(spec=httpx.AsyncClient)
    response = MagicMock(status_code=200)
    response.json.return_value = {"statusCode": 200, "status": "success", "data": listed}
    client.get.return_value = response
    assert await fetch_instances("p", BearerAuth("tok"), _client=client) == listed
    assert client.get.call_args.args[0].endswith("/api/deploy/projects/p/instances")


@pytest.mark.asyncio
async def test_fetch_instances_passes_studios_refusal_through():
    from kirak.cli.deploy.client import fetch_instances

    client = AsyncMock(spec=httpx.AsyncClient)
    response = MagicMock(status_code=404, headers={})
    response.json.return_value = {"statusCode": 404, "error": "PROJECT_NOT_FOUND", "message": "No such project"}
    client.get.return_value = response
    with pytest.raises(K1Error) as raised:
        await fetch_instances("p", BearerAuth("tok"), _client=client)
    assert raised.value.code == "PROJECT_NOT_FOUND"


# ---- the draft endpoint

@pytest.mark.asyncio
async def test_create_draft_posts_the_type_and_name_and_returns_the_row():
    from kirak.cli.deploy.client import create_draft

    client = _mock_client(201, {"data": {"instance": {"id": "i9", "name": "qa", "target": "byoc", "status": "draft"}}})
    row = await create_draft("p1", BearerAuth("tok"), "byoc", "qa", "t3.small", "aws", None, _client=client)

    assert row["id"] == "i9"
    url = client.post.call_args.args[0]
    assert url.endswith("/api/deploy/projects/p1/instances")
    assert client.post.call_args.kwargs["json"] == {"target": "byoc", "name": "qa", "size": "t3.small", "cloud": "aws",
                                                      "accepts_draft": True}
    assert client.post.call_args.kwargs["headers"]["Authorization"] == "Bearer tok"


@pytest.mark.asyncio
async def test_create_draft_refused_raises_studios_code():
    from kirak.cli.deploy.client import create_draft

    client = _mock_client(409, {"error": "NOT_DEPLOYABLE", "message": "Your plan has no room", "data": {}})
    with pytest.raises(K1Error) as raised:
        await create_draft("p1", BearerAuth("tok"), "elastic", "qa", _client=client)
    assert raised.value.code == "NOT_DEPLOYABLE"


@pytest.mark.asyncio
async def test_create_draft_without_an_id_is_an_error():
    from kirak.cli.deploy.client import create_draft

    with pytest.raises(K1Error) as raised:
        await create_draft("p1", BearerAuth("tok"), "edge", "qa", _client=_mock_client(201, {"data": {}}))
    assert raised.value.code == "STUDIO_ERROR"


@pytest.mark.asyncio
async def test_create_draft_without_a_type_leaves_the_choice_to_studio():
    from kirak.cli.deploy.client import create_draft

    client = _mock_client(201, {"data": {"instance": {"id": "i9", "name": "qa", "status": "draft"}}})
    await create_draft("p1", BearerAuth("tok"), None, "qa", _client=client)

    assert client.post.call_args.kwargs["json"] == {"name": "qa", "accepts_draft": True}

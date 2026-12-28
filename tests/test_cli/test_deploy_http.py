# SPDX-License-Identifier: Apache-2.0
"""One HTTP client per deploy: every request of `kirak deploy` goes through it, the login goes to Studio only, and
the version check runs beside the local checks."""
import asyncio
import json
import signal
import threading
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from typer.testing import CliRunner

import kirak.cli.deploy.version_check as vc
from kirak.cli import update_notice
from kirak.__version__ import __version__
from kirak.cli import _app
from kirak.cli.deploy import client as deploy_client
from kirak.cli.deploy import engine
from kirak.cli.deploy.client import STUDIO_URL, BearerAuth, K1Error, create_draft, fetch_instances
from kirak.core.problems import CommandError, error
from tests.test_cli.project_files import PRODUCTION, PROJECT_ID, instance_list, studio_text, write_studio_file
from tests.test_cli.test_deploy_agent import TWO

runner = CliRunner()

ONE = {PRODUCTION: TWO[PRODUCTION]}
STUDIO_HOST = httpx.URL(STUDIO_URL).host
PYPI_HOST = httpx.URL(update_notice.PYPI_URL).host
LOGIN_HEADERS = ("authorization", "x-kirak-claim-token")
LIVE = {"state": "validated", "step": "deploying", "project_id": PROJECT_ID, "version": 2, "url": "https://x.kirak.dev"}
RealClient = httpx.AsyncClient


class Studio:
    """The answers of a Studio (and PyPI) to every client the code under test makes. `answers` overrides one by the
    end of its path: a response, or an async function of the request."""

    def __init__(self, monkeypatch, **answers):
        self.clients = []
        self.requests = []
        self.answers = {
            "supported-version": httpx.Response(200, json={"data": {"kirak_version": __version__}}),
            "json": httpx.Response(200, json={"info": {"version": __version__}}),  # PyPI
            "instances": httpx.Response(200, json={"data": instance_list(PROJECT_ID, ONE)}),
            "env": httpx.Response(200, json={"data": {"saved": ["OPENAI_API_KEY"]}}),
            "deploy": httpx.Response(202, json={"data": {"job_id": "j1", "project_id": PROJECT_ID,
                                                         "project_json": studio_text(PROJECT_ID)}}),
            "j1": httpx.Response(200, json={"data": LIVE}),
            **{name.replace("_", "-"): answer for name, answer in answers.items()},
        }
        studio = self

        class Client(RealClient):
            def __init__(self, **options):
                super().__init__(transport=httpx.MockTransport(studio.answer), **options)
                studio.clients.append(self)

        monkeypatch.setattr(httpx, "AsyncClient", Client)
        monkeypatch.setattr(deploy_client, "_POLL_MIN", 0.0)

    async def answer(self, request):
        assert not self.clients[-1].is_closed
        await request.aread()  # its body, for a test to look at
        self.requests.append(request)
        answer = self.answers[request.url.path.rsplit("/", 1)[1]]
        return answer if isinstance(answer, httpx.Response) else await answer(request)

    def paths(self, host=STUDIO_HOST):
        return [request.url.path.rsplit("/", 1)[1] for request in self.requests if request.url.host == host]


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A folder that deployed before, with a secret, and a login."""
    monkeypatch.delenv(vc.SKIP_ENV_VAR, raising=False)
    monkeypatch.setenv("KIRAK_API_KEY", "the-login")
    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text('{"name": "test"}')
    (root / ".env").write_text("OPENAI_API_KEY=sk-abc\n")
    write_studio_file(root, PROJECT_ID, ONE)
    return root


@pytest.fixture
def valid(monkeypatch):
    """The local checks find nothing."""
    monkeypatch.setattr(engine, "_local_problems", lambda root: [])


def _hanging(state):
    """An answer that never comes: it says when it was asked and when it was cancelled."""
    async def hang(_request):
        state["asked"].set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise
    state["asked"] = threading.Event()
    return hang


# ---- one client

async def test_every_request_of_a_redeploy_goes_through_one_client_closed_at_the_end(project, valid, monkeypatch):
    running = httpx.Response(200, json={"data": {"state": "validating", "step": "checking"}})
    answers = [running, running, httpx.Response(200, json={"data": LIVE})]

    async def poll(_request):
        return answers.pop(0)

    studio = Studio(monkeypatch, j1=poll)
    data, problems = await engine.execute_deploy(project)

    assert data["url"] == LIVE["url"], problems
    assert studio.paths() == ["supported-version", "instances", "env", "deploy", "j1", "j1", "j1", "instances"]
    assert len(studio.clients) == 1 and studio.clients[0].is_closed


async def test_the_retry_after_a_data_loss_question_uses_the_same_client(project, valid, monkeypatch):
    refused = {"state": "rejected", "error": {"code": "DATA_LOSS_BLOCKED", "message": "drops",
                                              "details": {"drops": ["table users"]}}}

    async def poll(_request):
        # The retry asks about the refused job again, before it uploads
        return httpx.Response(200, json={"data": LIVE if studio.paths().count("deploy") == 2 else refused})

    studio = Studio(monkeypatch, j1=poll)
    prompter = AsyncMock()
    prompter.confirm_data_loss = lambda drops: True
    data, _problems = await engine.execute_deploy(project, prompter=prompter)

    assert data["url"] == LIVE["url"] and studio.paths().count("deploy") == 2
    assert len(studio.clients) == 1 and studio.clients[0].is_closed


async def test_no_cloud_credential_found_here_is_sent_to_studio(project, valid, monkeypatch):
    """They are added in Kirak Studio, for --type own-cloud too."""
    monkeypatch.setenv("KIRAK_HOSTING_AWS_ACCESS_KEY", "AKIA-from-the-environment")
    (project / ".env").write_text("KIRAK_HOSTING_AWS_SECRET_KEY=secret-from-dotenv\nOPENAI_API_KEY=sk-abc\n")

    async def instances(request):
        if request.method == "POST":
            return httpx.Response(201, json={"data": {"instance": {"id": "i9", "name": "qa"}}})
        return httpx.Response(200, json={"data": instance_list(PROJECT_ID, ONE)})

    studio = Studio(monkeypatch, instances=instances)
    data, problems = await engine.execute_deploy(project, instance="qa", instance_type="own-cloud", cloud="aws")

    assert data["url"] == LIVE["url"], problems
    sent = b"".join(request.content for request in studio.requests)
    assert b'"cloud"' in sent and b"accepts_draft" in sent
    assert b"from-the-environment" not in sent and b"from-dotenv" not in sent


async def test_a_new_instance_is_made_through_the_same_client(project, valid, monkeypatch):
    async def instances(request):
        if request.method == "POST":
            return httpx.Response(201, json={"data": {"instance": {"id": "i9", "name": "qa"}}})
        return httpx.Response(200, json={"data": instance_list(PROJECT_ID, ONE)})

    studio = Studio(monkeypatch, instances=instances)
    data, problems = await engine.execute_deploy(project, instance="qa", instance_type="edge")

    assert data["url"] == LIVE["url"], problems
    assert "options" not in studio.paths() and len(studio.clients) == 1


async def test_a_pending_job_is_asked_about_through_the_same_client(project, valid, monkeypatch):
    (project / ".kirak" / "deploy.json").write_text(json.dumps({"pending_job": "j1"}))
    studio = Studio(monkeypatch)
    await engine.execute_deploy(project)

    assert studio.paths()[:2] == ["supported-version", "j1"] and len(studio.clients) == 1


async def test_the_client_is_closed_when_the_deploy_stops_or_fails(project, valid, monkeypatch):
    studio = Studio(monkeypatch, instances=httpx.Response(403, json={"error": "NOT_ALLOWED", "message": "no"}))
    data, problems = await engine.execute_deploy(project)
    assert data is None and problems[-1].code == "NOT_ALLOWED" and studio.clients[0].is_closed

    studio = Studio(monkeypatch)
    with patch("kirak.cli.deploy.bundler.build_bundle", side_effect=RuntimeError("disk")):
        with pytest.raises(RuntimeError):
            await engine.execute_deploy(project)
    assert studio.clients[0].is_closed


def test_an_idle_connection_outlives_a_menu_and_the_other_limits_stay_httpx_s():
    client = deploy_client.open_client()
    pool = client._transport._pool
    default = httpx.AsyncClient()._transport._pool

    assert pool._keepalive_expiry == 60
    assert (pool._max_connections, pool._max_keepalive_connections) == (
        default._max_connections, default._max_keepalive_connections)


# ---- the login goes to Studio only

@pytest.mark.parametrize("claim_token", [None, "ct-1"])
async def test_a_deploy_asks_pypi_nothing(project, valid, monkeypatch, claim_token):
    """A newer Kirak is the CLI's update notice: the deploy's client, which carries the login, never asks PyPI."""
    if claim_token:
        monkeypatch.delenv("KIRAK_API_KEY")
        (project / ".kirak" / "project.json").unlink()
        (project / ".kirak" / "deploy.json").write_text(json.dumps(
            {"preview_project_id": PROJECT_ID, "claim_token": claim_token}))
    studio = Studio(monkeypatch, supported_version=httpx.Response(200, json={"data": {}}))
    await engine.execute_deploy(project)

    assert [request for request in studio.requests if request.url.host == PYPI_HOST] == []
    assert len(studio.clients) == 1
    assert not any(name in studio.clients[0].headers for name in LOGIN_HEADERS)
    # The other side: Studio does get it, through the same client
    uploads = [request for request in studio.requests if request.url.path.endswith("/deploy")]
    assert uploads and all(any(name in request.headers for name in LOGIN_HEADERS) for request in uploads)


@pytest.mark.parametrize("path", ["instances", "env", "deploy", "j1"])
@pytest.mark.parametrize("status", [302, 307, 308])
async def test_a_request_with_the_login_never_follows_a_redirect(project, valid, monkeypatch, path, status):
    """httpx drops only Authorization when a redirect leaves the host, not the claim token's header."""
    away = httpx.Response(status, headers={"Location": f"https://elsewhere.test/{path}"})
    studio = Studio(monkeypatch, **{path: away})
    try:
        await engine.execute_deploy(project)
    except ValueError:
        pass  # an answer of the redirect that is not the upload's

    assert path in studio.paths()
    assert studio.paths("elsewhere.test") == []


async def test_the_version_check_s_redirect_carries_no_login(project, valid, monkeypatch):
    studio = Studio(monkeypatch, supported_version=httpx.Response(302, headers={"Location": "https://moved.test/v/json"}))
    await engine.execute_deploy(project)

    [moved] = [request for request in studio.requests if request.url.host == "moved.test"]
    assert not any(name in moved.headers for name in LOGIN_HEADERS)


# ---- side by side

async def test_the_version_check_and_the_local_checks_run_at_the_same_time(tmp_path, monkeypatch):
    """Each side waits for the other to start."""
    asked, checking = threading.Event(), threading.Event()

    async def version(_url, _client):
        asked.set()
        assert await asyncio.to_thread(checking.wait, 10)

    def local(_root):
        checking.set()
        assert asked.wait(10)
        return [error("LOCAL", "found")]

    monkeypatch.setattr(engine, "check_studio_version", version)
    monkeypatch.setattr(engine, "_local_problems", local)

    assert [p.code for p in await engine.run_preflight(tmp_path, None)] == ["LOCAL"]


async def test_a_version_mismatch_and_validation_errors_are_both_reported_in_order(project, monkeypatch):
    (project / "kirak.json").write_text('{"database": {"name": 5}}')
    monkeypatch.setattr(engine, "warn_if_tracked", lambda root: "tracked")
    Studio(monkeypatch, supported_version=httpx.Response(200, json={"data": {"kirak_version": "0.0.1"}}))
    _data, problems = await engine.execute_deploy(project)

    assert [p.code for p in problems][:4] == ["KIRAK_VERSION_MISMATCH", "DEPLOY_JSON_TRACKED", "VALIDATION_FAILED",
                                              "schema_type"]


async def test_a_local_error_keeps_its_code_and_cancels_the_version_check_before_the_client_closes(
        project, monkeypatch):
    state = {}
    closed_after_cancel = []

    def refuse(_root):
        assert state["asked"].wait(10)
        raise CommandError("BROKEN", "cannot be read")

    studio = Studio(monkeypatch, supported_version=_hanging(state))
    monkeypatch.setattr(engine, "_local_problems", refuse)
    real_close = RealClient.aclose
    monkeypatch.setattr(RealClient, "__aexit__", AsyncMock(
        side_effect=lambda *_args: closed_after_cancel.append(state.get("cancelled"))))
    with pytest.raises(CommandError) as raised:
        await engine.execute_deploy(project)

    assert raised.value.code == "BROKEN" and closed_after_cancel == [True]
    await real_close(studio.clients[0])


def test_ctrl_c_in_a_hanging_version_check_exits_130_without_waiting_for_it(project, monkeypatch):
    state = {}
    studio = Studio(monkeypatch, supported_version=_hanging(state))

    def interrupted(_root):
        assert state["asked"].wait(10)
        signal.raise_signal(signal.SIGINT)
        return []

    monkeypatch.setattr(engine, "_local_problems", interrupted)
    result = runner.invoke(_app, ["deploy", "--dir", str(project)])

    assert result.exit_code == 130, result.output
    assert "Cancelled. Nothing was deployed." in result.stderr
    assert state["cancelled"] and studio.clients[0].is_closed


# ---- the client itself

def test_an_ssl_cert_file_that_is_missing_is_an_error_that_names_it(project, monkeypatch, tmp_path):
    missing = str(tmp_path / "company.pem")
    monkeypatch.setenv("SSL_CERT_FILE", missing)
    result = runner.invoke(_app, ["deploy", "--dir", str(project)])

    assert result.exit_code == 1 and "Traceback" not in result.output
    assert "SSL_CERT_FILE" in result.stderr and missing in result.stderr
    assert "Code: STUDIO_UNREACHABLE" in result.stderr


async def _closing_server(answer):
    """(its URL, the requests it got, the server): it closes each connection after its answer without saying so."""
    requests = []

    async def serve(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        length = next((int(line.split(b":")[1]) for line in head.split(b"\r\n")
                       if line.lower().startswith(b"content-length:")), 0)
        await reader.readexactly(length)
        requests.append(head.split(b" ", 2)[0].decode())
        body = json.dumps(answer).encode()
        status = b"201 Created" if requests[-1] == "POST" else b"200 OK"
        writer.write(b"HTTP/1.1 " + status + b"\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    return f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}", requests, server


async def test_a_connection_studio_closed_during_a_menu_is_replaced(tmp_path):
    """A POST too: it is sent once, on a new connection, so no second draft is made."""
    url, requests, server = await _closing_server({"data": {"instance": {"id": "i9"}, "instances": []}})
    async with server, deploy_client.open_client() as client:
        auth = BearerAuth("tok")
        await fetch_instances("p1", auth, studio_url=url, _client=client)
        await asyncio.sleep(0.2)  # the server's close arrives
        made = await create_draft("p1", auth, "edge", "qa", studio_url=url, _client=client)

    assert made["id"] == "i9" and requests == ["GET", "POST"]


async def test_a_draft_request_that_got_no_answer_is_not_sent_again():
    sent = []

    def lost(request):
        sent.append(request)
        raise httpx.RemoteProtocolError("Server disconnected without sending a response.")

    async with httpx.AsyncClient(transport=httpx.MockTransport(lost)) as client:
        with pytest.raises(K1Error) as raised:
            await create_draft("p1", BearerAuth("tok"), "edge", "qa", _client=client)

    assert raised.value.code == "STUDIO_UNREACHABLE" and len(sent) == 1


async def test_the_bundle_is_checked_against_the_limit_the_version_check_read(project, valid, monkeypatch):
    from kirak.cli.deploy.bundler import build_bundle

    Studio(monkeypatch, supported_version=httpx.Response(
        200, json={"data": {"kirak_version": __version__, "max_upload_bytes": 10}}))
    with patch("kirak.cli.deploy.bundler.build_bundle", side_effect=build_bundle) as build:
        _data, problems = await engine.execute_deploy(project)

    assert build.call_args.kwargs["max_upload_bytes"] == 10 and problems[-1].code == "BUNDLE_TOO_LARGE"

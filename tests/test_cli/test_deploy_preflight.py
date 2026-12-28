# SPDX-License-Identifier: Apache-2.0
import errno
import socket
import ssl

import httpx
import pytest

import kirak.cli.deploy.version_check as vc
from tests.test_cli.https_server import https_server

STUDIO = "https://studio.test"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(vc.SKIP_ENV_VAR, raising=False)


class Network:
    """A client whose requests get `answers` in turn, the last one again and again: a response, or the error the
    request raises. `requests` are the ones it got."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self._answer))

    def _answer(self, request):
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def check_studio_version(self):
        return await vc.check_studio_version(STUDIO, self.client)


def _studio(version: str, **limits) -> httpx.Response:
    return httpx.Response(200, json={"data": {"kirak_version": version, **limits}})


def _failed(cause: Exception) -> httpx.ConnectError:
    """A request that failed on `cause`, as httpx raises it."""
    error = httpx.ConnectError(str(cause))
    error.__cause__ = cause
    return error




async def test_studio_version_blocks_a_different_version(monkeypatch):
    monkeypatch.setattr(vc, "__version__", "0.2.0")
    result = await Network(_studio("0.3.0")).check_studio_version()
    assert result is not None
    assert result.severity == "error"
    assert result.code == "KIRAK_VERSION_MISMATCH"
    assert "0.3.0" in result.message and "older" in result.message
    # Studio's version pinned, then the project brought to it
    assert "pip install kirak==0.3.0" in result.hint and "kirak upgrade --apply" in result.hint
    assert result.next == "pip install kirak==0.3.0"


async def test_studio_version_blocks_a_newer_cli_too(monkeypatch):
    monkeypatch.setattr(vc, "__version__", "0.4.0")
    result = await Network(_studio("0.3.0")).check_studio_version()
    assert result is not None and result.code == "KIRAK_VERSION_MISMATCH"
    # Going down, Studio's version pinned, and the project may have been written for the newer Kirak
    assert "newer" in result.message
    assert "pip install kirak==0.3.0" in result.hint and "kirak upgrade" not in result.hint
    assert "kirak_version" in result.hint
    assert result.next == "pip install kirak==0.3.0"


async def test_studio_version_passes_when_equal(monkeypatch):
    monkeypatch.setattr(vc, "__version__", "0.3.0")
    assert await Network(_studio("0.3.0")).check_studio_version() is None


async def test_a_slow_first_probe_alone_does_not_stop_the_deploy(monkeypatch):
    """The quick probe times out after 2 s: a slow network must not stop a deploy, so it is asked once more."""
    monkeypatch.setattr(vc, "__version__", "0.3.0")
    network = Network(httpx.ConnectTimeout("timed out"), _studio("0.3.0"))
    assert await network.check_studio_version() is None
    assert [request.extensions["timeout"]["connect"] for request in network.requests] == [vc._PROBE_TIMEOUT,
                                                                                         vc._RETRY_TIMEOUT]


async def test_studio_out_of_reach_stops_the_deploy_before_anything_is_built(monkeypatch):
    """It failed minutes later, after bundling and three upload attempts."""
    monkeypatch.setattr(vc, "__version__", "0.3.0")
    network = Network(_failed(OSError("network down")))
    result = await network.check_studio_version()
    assert len(network.requests) == 2
    assert result is not None and result.severity == "error"
    assert result.code == "STUDIO_UNREACHABLE"
    assert "cannot be reached" in result.message
    assert "Nothing was deployed" in result.hint and "not affected" in result.hint
    assert result.next == "kirak deploy"


@pytest.mark.parametrize("reason, cause", [
    (ConnectionRefusedError(errno.ECONNREFUSED, "[WinError 10061] No connection could be made"),
     "the connection was refused"),
    (socket.gaierror(11001, "getaddrinfo failed"), "the host name could not be resolved (DNS)"),
    (socket.timeout("timed out"), "the connection timed out"),
])
async def test_studio_out_of_reach_names_the_cause_not_the_os_text(monkeypatch, reason, cause):
    monkeypatch.setattr(vc, "__version__", "0.3.0")
    result = await Network(_failed(reason)).check_studio_version()
    assert result.message == f"Kirak Studio cannot be reached right now ({cause})."


async def test_a_timeout_without_a_text_still_names_its_cause(monkeypatch):
    """str() of an httpx timeout is empty: the message must not end in "()"."""
    monkeypatch.setattr(vc, "__version__", "0.3.0")
    result = await Network(httpx.ReadTimeout("")).check_studio_version()
    assert result.message == "Kirak Studio cannot be reached right now (the connection timed out)."


async def test_an_unverified_certificate_says_why_without_the_ssl_text(monkeypatch):
    monkeypatch.setattr(vc, "__version__", "0.3.0")
    failure = ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
                                              "certificate has expired (_ssl.c:1006)")
    failure.verify_message = "certificate has expired"
    result = await Network(_failed(failure)).check_studio_version()
    assert result.message == ("Kirak Studio cannot be reached: its certificate could not be verified "
                              "(certificate has expired).")


async def test_version_checks_trust_the_same_certificates_as_the_deploy_requests(monkeypatch, tmp_path):
    """The check uses the client it is given: the Windows store can hold an expired intermediate, which fails a
    valid server."""
    monkeypatch.setattr(vc, "__version__", "0.3.0")
    with https_server(tmp_path, {"data": {"kirak_version": "0.3.0"}}) as (url, certificate):
        async with httpx.AsyncClient(verify=ssl.create_default_context(cafile=certificate)) as client:
            assert await vc.check_studio_version(url, client) is None


async def test_a_certificate_that_cannot_be_verified_is_not_called_a_connection_problem(monkeypatch, tmp_path):
    monkeypatch.setattr(vc, "__version__", "0.3.0")
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    with https_server(tmp_path, {}) as (url, _certificate):
        async with httpx.AsyncClient() as client:
            result = await vc.check_studio_version(url, client)
    assert result is not None and result.code == "STUDIO_UNREACHABLE" and result.severity == "error"
    assert "certificate could not be verified" in result.message
    assert "SSL_CERT_FILE" in result.hint and "Check the connection" not in result.hint
    assert result.next == "kirak deploy"


@pytest.mark.parametrize("answer", [
    httpx.Response(200, content=b"not json"),
    httpx.Response(200, json={"data": {}}),
    httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=httpx.ByteStream(b"not gzip")),
    httpx.TooManyRedirects("Exceeded maximum allowed redirects."),
    httpx.UnsupportedProtocol("Request URL is missing an 'http://' or 'https://' protocol."),
])
async def test_an_answer_without_the_version_is_a_warning_not_a_block(monkeypatch, answer):
    monkeypatch.setattr(vc, "__version__", "0.3.0")
    result = await Network(answer).check_studio_version()
    assert result is not None
    assert result.severity == "warning"
    assert result.code == "STUDIO_VERSION_UNKNOWN"


async def test_studio_unavailable_stops_the_preflight_with_its_reason(monkeypatch):
    """Studio was reached and refused (its toolchain cannot run): an error with Studio's message,
    not the 'could not reach Studio' warning that let the deploy upload anyway."""
    monkeypatch.setattr(vc, "__version__", "0.3.0")
    refusal = httpx.Response(503, json={"statusCode": 503, "status": "error", "error": "STUDIO_UNAVAILABLE",
                                        "message": "Studio's Kirak toolchain cannot be run", "data": None})
    result = await Network(refusal).check_studio_version()
    assert result is not None
    assert result.severity == "error"
    assert result.code == "STUDIO_UNAVAILABLE"
    assert "Studio's Kirak toolchain cannot be run" in result.message


async def test_a_proxys_503_on_the_version_check_is_still_only_a_warning(monkeypatch):
    monkeypatch.setattr(vc, "__version__", "0.3.0")
    result = await Network(httpx.Response(503, content=b"<html>503</html>")).check_studio_version()
    assert result is not None and result.code == "STUDIO_VERSION_UNKNOWN"


async def test_studio_check_is_skipped_by_the_env_var(monkeypatch):
    monkeypatch.setenv(vc.SKIP_ENV_VAR, "1")
    network = Network(_studio("0.3.0"))
    assert await network.check_studio_version() is None
    assert network.requests == []


async def test_studio_s_upload_limit_is_kept_from_its_version_answer():
    named = Network(_studio("0.3.0", max_upload_bytes=5_000_000, preview_ttl_seconds=3600))
    await vc.fetch_studio_version(STUDIO, named.client)
    assert vc.studio_upload_limit() == 5_000_000

    await vc.fetch_studio_version(STUDIO, Network(_studio("0.3.0")).client)
    assert vc.studio_upload_limit() is None, "a Studio that names none: the bundler's default"


async def test_the_version_request_follows_a_redirect(monkeypatch):
    monkeypatch.setattr(vc, "__version__", "0.3.0")
    moved = httpx.Response(302, headers={"Location": "https://moved.test/version"})
    network = Network(moved, _studio("0.3.0"))
    assert await network.check_studio_version() is None
    assert network.requests[-1].url == "https://moved.test/version"

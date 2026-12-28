# SPDX-License-Identifier: Apache-2.0
import json
from unittest.mock import MagicMock, patch

import httpx
import pytest
from typer.testing import CliRunner

import kirak.cli.auth.token_store as ts
from kirak.cli import _app
from kirak.cli.auth.device_flow import (
    STUDIO_URL,
    DeviceFlowDenied,
    Approved,
    DeviceFlowError,
    DeviceFlowExpired,
    DeviceFlowPending,
    DeviceFlowState,
    initiate_device_flow,
    keep_device_code,
    poll_for_token,
)

runner = CliRunner()

_STATE = DeviceFlowState(
    device_code="dev_code_abc",
    user_code="ABCD-1234",
    verification_uri="https://studio.kirak.io/activate",
    expires_in=300,
    interval=1,
)


@pytest.fixture(autouse=True)
def browser(monkeypatch):
    """No test opens a real browser; each sees a desktop with a display."""
    opened = MagicMock(return_value=True)
    monkeypatch.setattr("webbrowser.open", opened)
    for name in ("SSH_CONNECTION", "SSH_TTY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DISPLAY", ":0")
    return opened


def _mock_httpx_response(status_code: int, body: dict) -> MagicMock:
    mock = MagicMock(spec=httpx.Response)
    mock.status_code = status_code
    mock.json.return_value = body
    mock.raise_for_status = MagicMock()
    return mock


def test_initiate_device_flow_returns_state():
    mock_client = MagicMock()
    mock_client.post.return_value = _mock_httpx_response(200, {
        "device_code": "dev_code_abc",
        "user_code": "ABCD-1234",
        "verification_uri": "https://studio.kirak.io/activate",
        "expires_in": 300,
        "interval": 5,
    })
    state = initiate_device_flow(_client=mock_client)
    assert state.user_code == "ABCD-1234"
    assert state.verification_uri == "https://studio.kirak.io/activate"
    assert state.interval == 5


def test_poll_for_token_returns_on_success():
    responses = [
        {"access_token": "tok_abc123"},
    ]
    mock_client = MagicMock()
    mock_client.post.side_effect = [_mock_httpx_response(200, r) for r in responses]
    token = poll_for_token(_STATE, _client=mock_client, _sleep=lambda _: None)
    assert token.token == "tok_abc123"


def test_poll_for_token_retries_on_authorization_pending():
    responses = [
        {"error": "authorization_pending"},
        {"error": "authorization_pending"},
        {"access_token": "tok_xyz"},
    ]
    mock_client = MagicMock()
    mock_client.post.side_effect = [_mock_httpx_response(200, r) for r in responses]
    token = poll_for_token(_STATE, _client=mock_client, _sleep=lambda _: None)
    assert token.token == "tok_xyz"
    assert mock_client.post.call_count == 3


def test_poll_for_token_retries_after_a_dropped_connection():
    # Studio's keep-alive timeout equals the poll interval, so a reused connection can be
    # closed by the server just as the next poll is sent (WinError 10053 on Windows)
    mock_client = MagicMock()
    mock_client.post.side_effect = [
        httpx.RemoteProtocolError("Server disconnected"),
        httpx.ConnectError("connection aborted"),
        _mock_httpx_response(200, {"access_token": "tok_after_retry"}),
    ]
    token = poll_for_token(_STATE, _client=mock_client, _sleep=lambda _: None)
    assert token.token == "tok_after_retry"
    assert mock_client.post.call_count == 3


def test_poll_for_token_waits_while_studio_restarts():
    """The proxy's 502 is an HTML page."""
    down = MagicMock(spec=httpx.Response, status_code=502)
    down.json.side_effect = ValueError("Expecting value: line 1 column 1 (char 0)")
    mock_client = MagicMock(spec=httpx.Client)
    mock_client.post.side_effect = [down, _mock_httpx_response(200, {"access_token": "tok"})]
    assert poll_for_token(_STATE, _client=mock_client, _sleep=lambda _: None).token == "tok"


def test_poll_for_token_increases_interval_on_slow_down():
    intervals = []
    responses = [
        {"error": "slow_down"},
        {"access_token": "tok_slow"},
    ]
    mock_client = MagicMock()
    mock_client.post.side_effect = [_mock_httpx_response(200, r) for r in responses]

    def capture_sleep(secs):
        intervals.append(secs)

    poll_for_token(_STATE, _client=mock_client, _sleep=capture_sleep)
    assert intervals[1] > intervals[0]


def test_poll_for_token_raises_on_expired():
    mock_client = MagicMock()
    mock_client.post.return_value = _mock_httpx_response(200, {"error": "expired_token"})
    with pytest.raises(DeviceFlowExpired):
        poll_for_token(_STATE, _client=mock_client, _sleep=lambda _: None)


def test_poll_for_token_raises_on_denied():
    mock_client = MagicMock()
    mock_client.post.return_value = _mock_httpx_response(200, {"error": "access_denied"})
    with pytest.raises(DeviceFlowDenied):
        poll_for_token(_STATE, _client=mock_client, _sleep=lambda _: None)


def test_device_flow_refuses_a_remote_plain_http_studio_url():
    mock_client = MagicMock(spec=httpx.Client)

    with pytest.raises(ValueError):
        initiate_device_flow("http://studio.example.com", _client=mock_client)
    with pytest.raises(ValueError):
        poll_for_token(_STATE, "http://studio.example.com", _client=mock_client, _sleep=lambda _: None)

    mock_client.post.assert_not_called()


def test_login_command_stores_token(tmp_path, monkeypatch):
    config_path = tmp_path / "creds.json"
    monkeypatch.setattr(ts, "_config_path", lambda: config_path)
    monkeypatch.setattr(ts, "keyring", None)

    with patch("kirak.cli.commands.login.initiate_device_flow", return_value=_STATE), \
         patch("kirak.cli.commands.login.poll_for_token", return_value=Approved("stored_token")):
        result = runner.invoke(_app, ["login"])

    assert result.exit_code == 0
    assert config_path.exists()
    data = json.loads(config_path.read_text())
    assert data["token"] == "stored_token"


def test_logout_command_clears_token(tmp_path, monkeypatch):
    config_path = tmp_path / "creds.json"
    config_path.write_text(json.dumps({"token": "old_token", "studio_url": ""}))
    monkeypatch.setattr(ts, "_config_path", lambda: config_path)
    monkeypatch.setattr(ts, "keyring", None)
    monkeypatch.delenv("KIRAK_API_KEY", raising=False)

    result = runner.invoke(_app, ["logout"])
    assert result.exit_code == 0
    assert not config_path.exists()


def _stored_login(tmp_path, monkeypatch, token="cli_token"):
    from kirak.cli.auth.device_flow import STUDIO_URL

    config_path = tmp_path / "creds.json"
    config_path.write_text(json.dumps({"token": token, "studio_url": STUDIO_URL}))
    monkeypatch.setattr(ts, "_config_path", lambda: config_path)
    monkeypatch.setattr(ts, "keyring", None)
    return config_path


@pytest.mark.parametrize("code_studio, kept", [("this", False), ("https://other.example", True)])
def test_logout_drops_the_login_a_claim_may_have_approved(tmp_path, monkeypatch, code_studio, kept):
    """The next deploy would turn the kept device code into a login again. Another Studio's is not this logout's."""
    from kirak.cli.auth.device_flow import STUDIO_URL, DeviceFlowState, keep_device_code, kept_device_code

    _stored_login(tmp_path, monkeypatch)
    monkeypatch.delenv("KIRAK_API_KEY", raising=False)
    studio = STUDIO_URL if code_studio == "this" else code_studio
    keep_device_code(DeviceFlowState("dc", "WXYZ-2345", "https://studio.example/auth/activate", 3600, 5), studio)

    with patch("httpx.post", return_value=MagicMock(status_code=200)):
        assert runner.invoke(_app, ["logout"]).exit_code == 0

    assert (kept_device_code(studio) is not None) is kept


def test_logout_revokes_the_stored_token_while_the_api_key_is_set(tmp_path, monkeypatch):
    config_path = _stored_login(tmp_path, monkeypatch)
    monkeypatch.setenv("KIRAK_API_KEY", "the_api_key")

    with patch("httpx.post", return_value=MagicMock(status_code=200)) as mock_post:
        result = runner.invoke(_app, ["logout"])

    assert result.exit_code == 0
    assert mock_post.call_args.kwargs["json"] == {"token": "cli_token"}
    assert not config_path.exists()


def test_logout_warns_that_the_api_key_still_authenticates(tmp_path, monkeypatch):
    _stored_login(tmp_path, monkeypatch)
    monkeypatch.setenv("KIRAK_API_KEY", "the_api_key")

    with patch("httpx.post", return_value=MagicMock(status_code=200)):
        result = runner.invoke(_app, ["logout", "--json"])

    data = json.loads(result.stdout)
    assert data["ok"] is True
    assert [p["code"] for p in data["problems"]] == ["API_KEY_IN_USE"]
    assert "KIRAK_API_KEY" in data["problems"][0]["message"]
    assert "the_api_key" not in result.output


def test_logout_without_api_key_has_no_warning(tmp_path, monkeypatch):
    _stored_login(tmp_path, monkeypatch)
    monkeypatch.delenv("KIRAK_API_KEY", raising=False)

    with patch("httpx.post", return_value=MagicMock(status_code=200)):
        result = runner.invoke(_app, ["logout"])

    assert result.exit_code == 0
    assert result.stderr == ""
    assert result.stdout == "ok     Logged out\n"


def test_logout_text_shows_a_failed_revoke_as_a_warn_line(tmp_path, monkeypatch):
    _stored_login(tmp_path, monkeypatch)
    monkeypatch.delenv("KIRAK_API_KEY", raising=False)

    with patch("httpx.post", return_value=MagicMock(status_code=500)):
        result = runner.invoke(_app, ["logout"])

    assert result.exit_code == 0
    assert result.stdout == "ok     Logged out\n"
    assert result.stderr == ("warn   Could not revoke the login in Studio (Studio returned HTTP 500); it was removed "
                             "from this machine only.\n")


def test_logout_keeps_the_login_of_another_studio(tmp_path, monkeypatch):
    config_path = _stored_login(tmp_path, monkeypatch)
    monkeypatch.delenv("KIRAK_API_KEY", raising=False)

    with patch("httpx.post") as mock_post:
        result = runner.invoke(_app, ["logout", "--studio-url", "http://127.0.0.1:9"])

    assert result.exit_code == 0
    mock_post.assert_not_called()
    assert json.loads(config_path.read_text())["token"] == "cli_token"


@pytest.mark.parametrize("revoke", [
    {"side_effect": httpx.ConnectError("connection refused")},
    {"return_value": MagicMock(status_code=500)},
])
def test_failed_revoke_is_a_warning(tmp_path, monkeypatch, revoke):
    config_path = _stored_login(tmp_path, monkeypatch)
    monkeypatch.delenv("KIRAK_API_KEY", raising=False)

    with patch("httpx.post", **revoke):
        result = runner.invoke(_app, ["logout", "--json"])

    data = json.loads(result.stdout)
    assert result.exit_code == 0
    assert [p["code"] for p in data["problems"]] == ["REVOKE_FAILED"]
    assert not config_path.exists()


def test_login_warns_that_the_api_key_wins(tmp_path, monkeypatch):
    monkeypatch.setattr(ts, "_config_path", lambda: tmp_path / "creds.json")
    monkeypatch.setattr(ts, "keyring", None)
    monkeypatch.setenv("KIRAK_API_KEY", "the_api_key")

    with patch("kirak.cli.commands.login.initiate_device_flow", return_value=_STATE), \
         patch("kirak.cli.commands.login.poll_for_token", return_value=Approved("stored_token")):
        text = runner.invoke(_app, ["login"])
        as_json = runner.invoke(_app, ["login", "--json"])

    assert text.exit_code == 0
    assert "KIRAK_API_KEY" in text.stderr
    problems = json.loads(as_json.stdout)["problems"]
    assert [(p["severity"], p["code"]) for p in problems] == [("warning", "API_KEY_IN_USE")]


# ---- device flow: each condition has its own uppercase code ----

def test_initiate_reports_an_unreachable_studio():
    mock_client = MagicMock(spec=httpx.Client)
    mock_client.post.side_effect = httpx.ConnectError("connection refused")
    with pytest.raises(DeviceFlowError) as exc:
        initiate_device_flow(_client=mock_client)
    assert exc.value.code == "STUDIO_UNREACHABLE"


def test_an_unreachable_studio_at_login_names_the_cause_not_the_os_text():
    raw = ConnectionRefusedError(10061, "[WinError 10061] No connection could be made")
    failure = httpx.ConnectError(str(raw))
    failure.__cause__ = raw
    mock_client = MagicMock(spec=httpx.Client)
    mock_client.post.side_effect = failure
    with pytest.raises(DeviceFlowError) as exc:
        initiate_device_flow(_client=mock_client)
    assert str(exc.value) == "Studio cannot be reached (the connection was refused)."


def test_initiate_reports_studios_error_name_uppercased():
    mock_client = MagicMock(spec=httpx.Client)
    mock_client.post.return_value = _mock_httpx_response(400, {"error": "invalid_client"})
    with pytest.raises(DeviceFlowError) as exc:
        initiate_device_flow(_client=mock_client)
    assert exc.value.code == "INVALID_CLIENT"


def test_initiate_reports_an_answer_without_a_code():
    page = MagicMock(spec=httpx.Response, status_code=404)
    page.json.side_effect = ValueError("not json")
    mock_client = MagicMock(spec=httpx.Client)
    mock_client.post.return_value = page
    with pytest.raises(DeviceFlowError) as exc:
        initiate_device_flow(_client=mock_client)
    assert exc.value.code == "STUDIO_ERROR"


@pytest.mark.parametrize("answer, code", [
    ({"error": "expired_token"}, "EXPIRED_TOKEN"),
    ({"error": "access_denied"}, "ACCESS_DENIED"),
    ({"error": "invalid_grant"}, "INVALID_GRANT"),
])
def test_poll_reports_each_refusal_with_its_code(answer, code):
    mock_client = MagicMock()
    mock_client.post.return_value = _mock_httpx_response(200 if code != "INVALID_GRANT" else 400, answer)
    with pytest.raises(DeviceFlowError) as exc:
        poll_for_token(_STATE, _client=mock_client, _sleep=lambda _: None)
    assert exc.value.code == code


def test_poll_with_a_timeout_returns_pending_instead_of_waiting_for_the_code_to_expire():
    mock_client = MagicMock()
    mock_client.post.return_value = _mock_httpx_response(200, {"error": "authorization_pending"})
    with pytest.raises(DeviceFlowPending) as exc:
        poll_for_token(_STATE, _client=mock_client, _sleep=lambda _: None, timeout=0)
    assert exc.value.code == "AUTHORIZATION_PENDING"
    assert mock_client.post.call_count == 1


# ---- kirak login: the shared envelope ----

@pytest.fixture
def store(tmp_path, monkeypatch):
    """The credentials and the kept device code in tmp_path; no keyring, no KIRAK_API_KEY."""
    monkeypatch.setattr(ts, "_config_path", lambda: tmp_path / "creds.json")
    monkeypatch.setattr(ts, "keyring", None)
    monkeypatch.delenv("KIRAK_API_KEY", raising=False)
    return tmp_path


def _envelope(result):
    data = json.loads(result.stdout)
    assert data["command"] == "login"
    return data


def test_login_json_writes_the_envelope_with_the_url_on_stderr(store):
    with patch("kirak.cli.commands.login.initiate_device_flow", return_value=_STATE), \
         patch("kirak.cli.commands.login.poll_for_token", return_value=Approved("tok")):
        result = runner.invoke(_app, ["login", "--json"])

    data = _envelope(result)
    assert result.exit_code == 0
    assert data["ok"] is True and data["data"]["status"] == "authenticated"
    assert _STATE.user_code in result.stderr


def test_login_text_prints_the_url_and_code_to_stderr(store):
    with patch("kirak.cli.commands.login.initiate_device_flow", return_value=_STATE), \
         patch("kirak.cli.commands.login.poll_for_token", return_value=Approved("tok")):
        result = runner.invoke(_app, ["login"])

    assert result.exit_code == 0
    assert _STATE.verification_uri in result.stderr and _STATE.user_code in result.stderr
    assert result.stdout == "ok     Logged in\n"


def test_login_opens_the_browser_and_prints_the_url_as_fallback(store, browser):
    with patch("kirak.cli.commands.login.initiate_device_flow", return_value=_STATE), \
         patch("kirak.cli.commands.login.poll_for_token", return_value=Approved("tok")):
        result = runner.invoke(_app, ["login"])

    browser.assert_called_once_with(_STATE.verification_uri)
    assert result.stderr.splitlines() == [
        "hint   Opened the browser to log in. If it did not open, go to:",
        f"       {_STATE.verification_uri}",
        "       Code: ABCD-1234",
        "hint   Waiting for the login to be approved in the browser...",
    ]


@pytest.mark.parametrize("env", [{"SSH_CONNECTION": "10.0.0.1 22 10.0.0.2 22"}, {"SSH_TTY": "/dev/pts/0"}])
def test_login_over_ssh_prints_the_url_without_opening_a_browser(store, browser, monkeypatch, env):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with patch("kirak.cli.commands.login.initiate_device_flow", return_value=_STATE), \
         patch("kirak.cli.commands.login.poll_for_token", return_value=Approved("tok")):
        result = runner.invoke(_app, ["login"])

    assert browser.call_count == 0
    assert "hint   To log in, open:" in result.stderr and _STATE.verification_uri in result.stderr


def test_login_on_linux_without_a_display_does_not_open_a_browser(store, browser, monkeypatch):
    monkeypatch.setattr("kirak.cli.commands.login.sys.platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    with patch("kirak.cli.commands.login.initiate_device_flow", return_value=_STATE), \
         patch("kirak.cli.commands.login.poll_for_token", return_value=Approved("tok")):
        runner.invoke(_app, ["login"])

    assert browser.call_count == 0


@pytest.mark.parametrize("args", [["login", "--json"], ["login", "--no-wait"], ["login", "--no-wait", "--json"]])
def test_login_json_and_no_wait_never_open_a_browser(store, browser, args):
    with patch("kirak.cli.commands.login.initiate_device_flow", return_value=_STATE), \
         patch("kirak.cli.commands.login.poll_for_token", return_value=Approved("tok")):
        result = runner.invoke(_app, args)

    assert result.exit_code == 0
    assert browser.call_count == 0


def test_login_with_the_api_key_set_says_it_is_used(store, monkeypatch):
    monkeypatch.setenv("KIRAK_API_KEY", "the_api_key")
    with patch("kirak.cli.commands.login.initiate_device_flow", return_value=_STATE), \
         patch("kirak.cli.commands.login.poll_for_token", return_value=Approved("tok")):
        result = runner.invoke(_app, ["login"])

    assert result.stdout == "ok     Logged in\n       Using KIRAK_API_KEY\n"
    assert result.stderr.splitlines()[-1].startswith("warn   KIRAK_API_KEY is set")


def test_login_reports_an_unreachable_studio_in_the_envelope(store):
    unreachable = DeviceFlowError("STUDIO_UNREACHABLE", "Studio cannot be reached (connection refused).")
    with patch("kirak.cli.commands.login.initiate_device_flow", side_effect=unreachable):
        result = runner.invoke(_app, ["login", "--json"])

    data = _envelope(result)
    assert result.exit_code == 1
    assert data["data"] is None
    assert [(p["code"], p["next"]) for p in data["problems"]] == [("STUDIO_UNREACHABLE", "kirak login")]


@pytest.mark.parametrize("failure, code", [
    (DeviceFlowExpired(), "EXPIRED_TOKEN"),
    (DeviceFlowDenied(), "ACCESS_DENIED"),
])
def test_login_reports_the_device_flow_condition_not_a_catch_all(store, failure, code):
    with patch("kirak.cli.commands.login.initiate_device_flow", return_value=_STATE), \
         patch("kirak.cli.commands.login.poll_for_token", side_effect=failure):
        as_json = runner.invoke(_app, ["login", "--json"])
        text = runner.invoke(_app, ["login"])

    assert as_json.exit_code == 1
    assert [p["code"] for p in _envelope(as_json)["problems"]] == [code]
    assert "login_failed" not in as_json.stdout
    assert text.exit_code == 1
    assert "next: kirak login" in text.stderr


# ---- kirak login --no-wait / --wait ----

def test_login_no_wait_keeps_the_device_code_and_exits_pending(store):
    with patch("kirak.cli.commands.login.initiate_device_flow", return_value=_STATE), \
         patch("kirak.cli.commands.login.poll_for_token") as poll:
        result = runner.invoke(_app, ["login", "--no-wait", "--json"])

    data = _envelope(result)
    assert result.exit_code == 0
    assert poll.call_count == 0
    assert data["ok"] is True
    assert data["data"] == {"status": "pending", "user_code": "ABCD-1234",
                            "verification_uri": _STATE.verification_uri, "expires_in": 300}
    [problem] = data["problems"]
    assert (problem["severity"], problem["code"], problem["next"]) == (
        "warning", "AUTHORIZATION_PENDING", "kirak login --wait")
    assert _STATE.verification_uri in problem["hint"]
    assert ts.load_device_code(STUDIO_URL)["device_code"] == "dev_code_abc"
    assert not (store / "creds.json").exists()


def test_login_no_wait_text_prints_the_url_and_code_and_the_next_command(store):
    with patch("kirak.cli.commands.login.initiate_device_flow", return_value=_STATE):
        result = runner.invoke(_app, ["login", "--no-wait"])

    assert result.exit_code == 0
    assert _STATE.verification_uri in result.stdout and "ABCD-1234" in result.stdout
    assert "next: kirak login --wait" in result.stderr
    # The result is the URL and code on stdout; stderr says what to do next without repeating them
    assert _STATE.verification_uri not in result.stderr and "ABCD-1234" not in result.stderr


def test_login_wait_finishes_the_kept_login(store):
    keep_device_code(_STATE, STUDIO_URL)
    with patch("kirak.cli.commands.login.poll_for_token", return_value=Approved("approved_token")) as poll:
        result = runner.invoke(_app, ["login", "--wait", "--timeout", "30", "--json"])

    data = _envelope(result)
    assert result.exit_code == 0
    assert data["data"]["status"] == "authenticated" and data["problems"] == []
    assert poll.call_args.args[0].device_code == "dev_code_abc"
    assert poll.call_args.kwargs["timeout"] == 30
    assert ts.get_stored_token(STUDIO_URL) == "approved_token"
    assert ts.load_device_code(STUDIO_URL) is None


def test_login_wait_returns_pending_within_its_bound(store):
    keep_device_code(_STATE, STUDIO_URL)
    mock_client = MagicMock()
    mock_client.post.return_value = _mock_httpx_response(200, {"error": "authorization_pending"})

    # _STATE polls every second: one poll, then the 1-second bound is reached
    with patch("kirak.cli.auth.device_flow.httpx.Client", return_value=mock_client):
        result = runner.invoke(_app, ["login", "--wait", "--timeout", "1", "--json"])

    data = _envelope(result)
    assert result.exit_code == 0
    assert data["data"]["status"] == "pending"
    assert [(p["code"], p["next"]) for p in data["problems"]] == [("AUTHORIZATION_PENDING", "kirak login --wait")]
    assert ts.load_device_code(STUDIO_URL) is not None


def test_login_wait_without_a_kept_login_says_how_to_start_one(store):
    result = runner.invoke(_app, ["login", "--wait", "--json"])

    data = _envelope(result)
    assert result.exit_code == 1
    assert [(p["code"], p["next"]) for p in data["problems"]] == [("NO_PENDING_LOGIN", "kirak login --no-wait")]


@pytest.mark.parametrize("failure, code", [
    (DeviceFlowExpired(), "EXPIRED_TOKEN"),
    (DeviceFlowDenied(), "ACCESS_DENIED"),
])
def test_login_wait_forgets_an_expired_or_denied_login(store, failure, code):
    keep_device_code(_STATE, STUDIO_URL)
    with patch("kirak.cli.commands.login.poll_for_token", side_effect=failure):
        result = runner.invoke(_app, ["login", "--wait", "--json"])

    data = _envelope(result)
    assert result.exit_code == 1
    assert [(p["code"], p["next"]) for p in data["problems"]] == [(code, "kirak login --no-wait")]
    assert ts.load_device_code(STUDIO_URL) is None


def test_login_wait_on_a_login_that_expired_here_does_not_ask_studio(store):
    expired = DeviceFlowState("dev_code_abc", "ABCD-1234", _STATE.verification_uri, expires_in=0, interval=5)
    keep_device_code(expired, STUDIO_URL)
    with patch("kirak.cli.commands.login.poll_for_token") as poll:
        result = runner.invoke(_app, ["login", "--wait", "--json"])

    assert result.exit_code == 1
    assert [p["code"] for p in _envelope(result)["problems"]] == ["EXPIRED_TOKEN"]
    assert poll.call_count == 0


def test_login_no_wait_and_wait_together_is_a_usage_error(store):
    result = runner.invoke(_app, ["login", "--no-wait", "--wait", "--json"])

    assert result.exit_code == 2
    assert [p["code"] for p in _envelope(result)["problems"]] == ["bad_argument"]


# ---- Hint and next on a problem ----

def test_hint_and_next_are_in_the_json_only_when_set():
    from kirak.core.problems import error

    assert set(error("X", "m").to_dict()) == {"severity", "code", "message", "file", "path"}
    assert error("X", "m", hint="h", next="kirak login").to_dict()["next"] == "kirak login"


def test_the_approving_account_s_email_comes_with_the_token():
    mock_client = MagicMock()
    mock_client.post.side_effect = [_mock_httpx_response(200, {"access_token": "tok", "email": "dev@example.com"})]
    assert poll_for_token(_STATE, _client=mock_client, _sleep=lambda _: None) == Approved("tok", "dev@example.com")


def test_login_says_whom_it_is_logged_in_as_and_keeps_the_email(tmp_path, monkeypatch):
    from kirak.cli.auth import token_store as ts
    from kirak.cli.auth.device_flow import STUDIO_URL

    monkeypatch.delenv("KIRAK_API_KEY", raising=False)
    monkeypatch.setattr(ts, "keyring", None)
    monkeypatch.setattr(ts, "_config_path", lambda: tmp_path / "credentials.json")
    with patch("kirak.cli.commands.login.initiate_device_flow", return_value=_STATE), \
         patch("kirak.cli.commands.login._open_browser", return_value=False), \
         patch("kirak.cli.commands.login.poll_for_token", return_value=Approved("tok", "dev@example.com")):
        text = runner.invoke(_app, ["login"])
    assert text.exit_code == 0, text.output
    assert "Logged in as dev@example.com" in text.stdout
    assert ts.get_stored_email(STUDIO_URL) == "dev@example.com"

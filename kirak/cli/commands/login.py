# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
kirak login / kirak logout, and the facts functions the Dev MCP kirak_login / kirak_logout tools share.

    kirak login              start a device login, open the browser (URL + code printed as fallback),
                             wait until approved (blocking)
    kirak login --no-wait    start it, print URL + code, keep the device code, exit 0 (pending)
    kirak login --wait       wait a bounded time for the kept device code: done, pending or its error
"""
from __future__ import annotations

import dataclasses
import os
import sys
from typing import Any, List, Optional

import typer

from kirak.cli import output
from kirak.cli.auth.device_flow import (
    ACCESS_DENIED,
    AUTHORIZATION_PENDING,
    EXPIRED_TOKEN,
    STUDIO_URL,
    DeviceFlowError,
    DeviceFlowPending,
    DeviceFlowState,
    initiate_device_flow,
    keep_device_code,
    kept_device_code,
    poll_for_token,
)
from kirak.cli.auth.token_store import (
    API_KEY_ENV,
    check_studio_url,
    clear_device_code,
    clear_token,
    get_stored_token,
    is_other_studio_login,
    load_device_code,
    store_token,
)
from kirak.cli.project import developer_redactor
from kirak.core.problems import CommandError, Problem, UsageError, warning

login_app = typer.Typer(name="login")

API_KEY_IN_USE = "API_KEY_IN_USE"
API_KEY_REFUSED = "API_KEY_REFUSED"
REVOKE_FAILED = "REVOKE_FAILED"
NO_PENDING_LOGIN = "NO_PENDING_LOGIN"
BAD_ARGUMENT = "bad_argument"

# Default and bound of `kirak login --wait`: under the 2-minute tool timeout of common agent shells
DEFAULT_WAIT_SECONDS = 60
LOGIN = "kirak login"
LOGIN_NO_WAIT = "kirak login --no-wait"
LOGIN_WAIT = "kirak login --wait"
WAITING = "Waiting for the login to be approved in the browser..."


def login_command(
    as_json: bool = typer.Option(False, "--json", help=output.JSON_OPTION_HELP),
    no_wait: bool = typer.Option(
        False, "--no-wait", help="Start the login, print the URL and code, and exit; finish it with --wait."),
    wait: bool = typer.Option(
        False, "--wait", help="Wait for the login --no-wait started, at most --timeout seconds."),
    timeout: float = typer.Option(
        DEFAULT_WAIT_SECONDS, "--timeout", min=1, help="With --wait: how many seconds to wait for the approval."),
    studio_url: str = typer.Option(STUDIO_URL, "--studio-url", hidden=True),
) -> None:
    """Authenticate with Kirak Studio via browser (device code flow)."""
    output.run("login", as_json, lambda: _login_facts(studio_url, no_wait, wait, timeout, as_json),
               _render_login, developer_redactor, problems_render=_render_problems)


def _login_facts(studio_url: str, no_wait: bool, wait: bool, timeout: float, as_json: bool) -> output.Result:
    if no_wait and wait:
        raise UsageError(BAD_ARGUMENT, "--no-wait and --wait cannot be used together.")
    _check_url(studio_url)
    if no_wait:
        return login_start_facts(studio_url)
    if wait:
        return login_wait_facts(studio_url, timeout)
    return _login_blocking(studio_url, as_json)


def login_start_facts(studio_url: str = STUDIO_URL) -> output.Result:
    """Start a device login and keep its device code on this machine: the pending result, which names the
    URL and code for the user and `kirak login --wait` to finish it."""
    state = _start(studio_url, LOGIN_NO_WAIT)
    keep_device_code(state, studio_url)
    return _pending(state)


def login_wait_facts(studio_url: str = STUDIO_URL, timeout: float = DEFAULT_WAIT_SECONDS) -> output.Result:
    """Wait at most `timeout` seconds for the kept device login: logged in, still pending, or its error."""
    state = kept_device_code(studio_url)
    if state is None:
        raise CommandError(NO_PENDING_LOGIN, "No login is waiting for approval on this machine.",
                           next=LOGIN_NO_WAIT)
    if state.expires_in <= 0:
        clear_device_code()
        raise CommandError(EXPIRED_TOKEN, "The login code expired before it was approved.", next=LOGIN_NO_WAIT)
    try:
        approved = poll_for_token(state, studio_url, timeout=timeout)
    except DeviceFlowPending:
        return _pending(state)
    except DeviceFlowError as exc:
        if exc.code in (EXPIRED_TOKEN, ACCESS_DENIED):
            clear_device_code()
            raise CommandError(exc.code, str(exc), next=LOGIN_NO_WAIT) from exc
        raise CommandError(exc.code, str(exc), next=LOGIN_WAIT) from exc
    store_token(approved.token, studio_url, approved.email)
    clear_device_code()
    return _logged_in(studio_url, approved.email)


def api_key_login_facts(api_key: str, studio_url: str = STUDIO_URL) -> output.Result:
    """Check an API key with Studio and store it. Only a 401 refuses the key; any other failure (Studio
    unreachable or down) says nothing of it and is reported with its own code."""
    import asyncio

    from kirak.cli.deploy import client

    # /auth/me refuses API keys; the options call accepts any valid login and answers 401 otherwise,
    # which a bearer login turns into SESSION_EXPIRED
    try:
        asyncio.run(client.fetch_options(client.BearerAuth(api_key), studio_url))
    except client.K1Error as exc:
        if exc.code != client.SESSION_EXPIRED:
            raise
        raise CommandError(API_KEY_REFUSED,
                           "Studio refused the API key: it is invalid, revoked or expired. Nothing was stored.") from exc
    store_token(api_key, studio_url)
    return {"status": "authenticated", "method": "api_key"}, _api_key_warnings()


def _login_blocking(studio_url: str, as_json: bool) -> output.Result:
    state = _start(studio_url, LOGIN)
    # Progress, not the result: stderr, also with --json
    if as_json:
        typer.echo(f"Open: {state.verification_uri}", err=True)
        typer.echo(f"Code: {state.user_code}", err=True)
        typer.echo(WAITING, err=True)
    else:
        _say_open(state, _open_browser(state.verification_uri))
    try:
        approved = poll_for_token(state, studio_url)
    except DeviceFlowError as exc:
        raise CommandError(exc.code, str(exc), next=LOGIN) from exc
    store_token(approved.token, studio_url, approved.email)
    return _logged_in(studio_url, approved.email)


def _can_open_browser() -> bool:
    """Over SSH, or on Linux without a display, a browser would open on the remote machine or take over the
    terminal (lynx, w3m): the user gets the URL instead."""
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        return False
    if sys.platform in ("win32", "darwin"):
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _open_browser(url: str) -> bool:
    """Whether a browser was opened at `url`; the URL is printed either way."""
    import webbrowser

    if not _can_open_browser():
        return False
    try:
        return webbrowser.open(url)
    except webbrowser.Error:  # no usable browser: the printed URL is the fallback
        return False


def _say_open(state: DeviceFlowState, opened: bool) -> None:
    first = "Opened the browser to log in. If it did not open, go to:" if opened else "To log in, open:"
    rows = [(output.HINT_LABEL, first, ""), ("", state.verification_uri, ""), ("", f"Code: {state.user_code}", ""),
            (output.HINT_LABEL, WAITING, "")]
    output.echo(output.Gutter(rows), developer_redactor(), err=True)


def _check_url(studio_url: str) -> None:
    try:
        check_studio_url(studio_url)
    except ValueError as exc:
        raise UsageError(BAD_ARGUMENT, str(exc)) from exc


def _start(studio_url: str, retry: str) -> DeviceFlowState:
    try:
        return initiate_device_flow(studio_url)
    except DeviceFlowError as exc:
        raise CommandError(exc.code, str(exc), next=retry) from exc


def _pending(state: DeviceFlowState) -> output.Result:
    data = {
        "status": "pending",
        "user_code": state.user_code,
        "verification_uri": state.verification_uri,
        "expires_in": state.expires_in,
    }
    problem = warning(AUTHORIZATION_PENDING, "The login is waiting for approval in the browser.",
                      hint=f"Open {state.verification_uri} and confirm the code {state.user_code}.",
                      next=LOGIN_WAIT)
    return data, [problem, *_api_key_warnings()]


def _logged_in(studio_url: str, email: Optional[str] = None) -> output.Result:
    data = {"status": "authenticated", "studio_url": studio_url, **({"email": email} if email else {})}
    return data, _api_key_warnings()


def _render_problems(problems: List[Problem]) -> Any:
    """The text result already shows the URL and code (stdout), so the pending warning leaves out its hint,
    which repeats them for --json readers."""
    return output.problems_view([dataclasses.replace(p, hint="") if p.code == AUTHORIZATION_PENDING else p
                                 for p in problems])


def _render_login(data: Any) -> Any:
    if data["status"] == "pending":
        return f"Open: {data['verification_uri']}\nCode: {data['user_code']}"
    # The account Studio named; a KIRAK_API_KEY login has none
    title = f"Logged in as {data['email']}" if data.get("email") else "Logged in"
    if os.environ.get(API_KEY_ENV):
        return output.ok(title, f"Using {API_KEY_ENV}")
    return output.ok(title)


def logout_command(
    as_json: bool = typer.Option(False, "--json", help=output.JSON_OPTION_HELP),
    studio_url: str = typer.Option(STUDIO_URL, "--studio-url", hidden=True),
) -> None:
    """Clear stored Kirak Studio authentication credentials."""
    output.run("logout", as_json, lambda: logout_facts(studio_url),
               lambda _data: output.ok("Logged out"), developer_redactor)


def logout_facts(studio_url: str = STUDIO_URL) -> output.Result:
    """Revoke the stored login in Studio (best effort) and remove it from this machine. A login issued
    by another Studio is kept: it could not be revoked here."""
    problems: List[Problem] = []
    token = get_stored_token(studio_url)
    if token:
        problems.extend(_try_revoke(token, studio_url))
    if not is_other_studio_login(studio_url):
        clear_token()
    if load_device_code(studio_url) is not None:
        # Approved by a claim or a browser since, it would log the next deploy in again
        clear_device_code()
    problems.extend(_api_key_warnings())
    return {"status": "logged_out"}, problems


def _api_key_warnings() -> List[Problem]:
    """KIRAK_API_KEY wins over the stored login, so logging in or out does not change what is used."""
    if not os.environ.get(API_KEY_ENV):
        return []
    return [warning(API_KEY_IN_USE,
                    f"{API_KEY_ENV} is set and is used instead of the stored login. Unset it to stop using it.")]


def _try_revoke(token: str, studio_url: str) -> List[Problem]:
    """A failed revoke does not stop the logout: the token is still removed from this machine."""
    import httpx

    try:
        response = httpx.post(f"{studio_url}/auth/revoke", json={"token": token}, timeout=5.0)
    except httpx.HTTPError as exc:
        return [_revoke_failed(str(exc))]
    if not 200 <= response.status_code < 300:
        return [_revoke_failed(f"Studio returned HTTP {response.status_code}")]
    return []


def _revoke_failed(reason: str) -> Problem:
    return warning(REVOKE_FAILED,
                   f"Could not revoke the login in Studio ({reason}); it was removed from this machine only.")

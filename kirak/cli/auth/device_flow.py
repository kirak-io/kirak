# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Callable, Optional, Tuple

import httpx

from kirak.cli.auth.token_store import check_studio_url, load_device_code, store_device_code

STUDIO_URL = os.environ.get("KIRAK_STUDIO_URL", "https://studio.kirak.io")
_DEVICE_CODE_PATH = "/auth/device/code"
_TOKEN_PATH = "/auth/device/token"
_CLIENT_ID = "kirak-cli"
_DEFAULT_INTERVAL = 5
_MAX_INTERVAL = 30

# Studio answers the RFC 8628 error names in lowercase (authorization_pending, ...); the CLI reports them
# uppercase, as every Studio code. Any other error name Studio sends is reported uppercased too.
AUTHORIZATION_PENDING = "AUTHORIZATION_PENDING"
EXPIRED_TOKEN = "EXPIRED_TOKEN"
ACCESS_DENIED = "ACCESS_DENIED"
INVALID_CLIENT = "INVALID_CLIENT"
STUDIO_UNREACHABLE = "STUDIO_UNREACHABLE"
STUDIO_ERROR = "STUDIO_ERROR"


class DeviceFlowError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class DeviceFlowExpired(DeviceFlowError):
    def __init__(self, message: str = "The login code expired before it was approved.") -> None:
        super().__init__(EXPIRED_TOKEN, message)


class DeviceFlowDenied(DeviceFlowError):
    def __init__(self, message: str = "The login was denied in the browser.") -> None:
        super().__init__(ACCESS_DENIED, message)


class DeviceFlowPending(DeviceFlowError):
    """Not approved yet when a bounded wait ran out; the device code is still valid."""

    def __init__(self, message: str = "The login is not approved yet.") -> None:
        super().__init__(AUTHORIZATION_PENDING, message)


@dataclass
class DeviceFlowState:
    device_code: str
    user_code: str
    verification_uri: str
    expires_in: int
    interval: int


def keep_device_code(state: DeviceFlowState, studio_url: str) -> None:
    """Keep a started login on this machine, so a later `kirak login --wait` can finish it."""
    store_device_code({
        "device_code": state.device_code,
        "user_code": state.user_code,
        "verification_uri": state.verification_uri,
        "interval": state.interval,
        "expires_at": time.time() + state.expires_in,
    }, studio_url)


def kept_device_code(studio_url: str) -> Optional[DeviceFlowState]:
    """The login kept for studio_url, its expires_in counted from now (0 once it expired); None if none."""
    record = load_device_code(studio_url)
    if record is None:
        return None
    return DeviceFlowState(
        device_code=record["device_code"],
        user_code=record["user_code"],
        verification_uri=record["verification_uri"],
        expires_in=max(0, int(record["expires_at"] - time.time())),
        interval=int(record["interval"]),
    )


def initiate_device_flow(
    studio_url: str = STUDIO_URL,
    _client: Optional[httpx.Client] = None,
    purpose: Optional[str] = None,
) -> DeviceFlowState:
    """`purpose` "claim": the login a preview's claim page approves, which Studio keeps for the preview's hour."""
    check_studio_url(studio_url)
    url = f"{studio_url}{_DEVICE_CODE_PATH}"
    own_client = _client is None
    client = _client or httpx.Client()
    try:
        try:
            response = client.post(
                url,
                json={"client_id": _CLIENT_ID, **({"purpose": purpose} if purpose else {})},
                timeout=10.0,
            )
        except httpx.TransportError as exc:
            from kirak.cli.deploy.client import network_cause  # only on this failure: login needs no deploy client
            raise DeviceFlowError(STUDIO_UNREACHABLE, f"Studio cannot be reached ({network_cause(exc)}).") from exc
        data = _json_object(response)
        if response.status_code != 200:
            raise _refusal(response.status_code, data)
        return DeviceFlowState(
            device_code=data["device_code"],
            user_code=data["user_code"],
            verification_uri=data["verification_uri"],
            expires_in=int(data.get("expires_in", 300)),
            interval=int(data.get("interval", _DEFAULT_INTERVAL)),
        )
    finally:
        if own_client:
            client.close()


@dataclass
class Approved:
    """An approved login: the token, and the approving account's email when Studio names it."""
    token: str
    email: Optional[str] = None


def poll_for_token(
    state: DeviceFlowState,
    studio_url: str = STUDIO_URL,
    _client: Optional[httpx.Client] = None,
    _sleep: Callable[[float], None] = time.sleep,
    timeout: Optional[float] = None,
) -> Approved:
    """The login once it is approved. With `timeout`, DeviceFlowPending when it is not approved within
    about that many seconds (one poll interval more at most), so a caller never waits for the code's lifetime."""
    check_studio_url(studio_url)
    url = f"{studio_url}{_TOKEN_PATH}"
    own_client = _client is None
    client = _client or httpx.Client()
    interval = state.interval
    deadline = time.monotonic() + state.expires_in
    wait_deadline = None if timeout is None else time.monotonic() + timeout
    try:
        while True:
            _sleep(interval)
            if time.monotonic() > deadline:
                raise DeviceFlowExpired()
            approved, interval = _poll_once(client, url, state.device_code, interval)
            if approved is not None:
                return approved
            if wait_deadline is not None and time.monotonic() >= wait_deadline:
                raise DeviceFlowPending()
    finally:
        if own_client:
            client.close()


def poll_kept_once(studio_url: str = STUDIO_URL, _client: Optional[httpx.Client] = None) -> Optional[Approved]:
    """One ask for the kept login, without waiting: the login once approved, else None. An expired or denied one is
    cleared; a Studio that cannot be asked now leaves it kept for the next command."""
    from kirak.cli.auth.token_store import clear_device_code

    state = kept_device_code(studio_url)
    if state is None:
        return None
    if state.expires_in <= 0:
        clear_device_code()
        return None
    own_client = _client is None
    client = _client or httpx.Client()
    try:
        approved, _interval = _poll_once(client, f"{studio_url}{_TOKEN_PATH}", state.device_code, state.interval)
    except (DeviceFlowExpired, DeviceFlowDenied):
        clear_device_code()
        return None
    except DeviceFlowError:
        return None
    finally:
        if own_client:
            client.close()
    if approved is not None:
        clear_device_code()
    return approved


def _poll_once(client: httpx.Client, url: str, device_code: str, interval: int) -> Tuple[Optional[Approved], int]:
    """One ask of the token endpoint: (the login, or None while not approved; the interval to wait next)."""
    try:
        response = client.post(
            url,
            json={
                "client_id": _CLIENT_ID,
                "device_code": device_code,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            },
            timeout=10.0,
        )
    except httpx.TransportError:
        # A dropped keep-alive connection or a network blip; the deadline bounds the retries
        return None, interval
    if response.status_code >= 500:
        # Studio is restarting, or its proxy answers for it (in HTML); the deadline bounds these too
        return None, interval
    data = _json_object(response)
    error = data.get("error")
    if error is None and response.status_code == 200 and isinstance(data.get("access_token"), str):
        email = data.get("email")
        return Approved(data["access_token"], email if isinstance(email, str) and email else None), interval
    if error == "authorization_pending":
        return None, interval
    if error == "slow_down":
        return None, min(interval + 5, _MAX_INTERVAL)
    if error == "expired_token":
        raise DeviceFlowExpired()
    if error == "access_denied":
        raise DeviceFlowDenied()
    raise _refusal(response.status_code, data)


def _json_object(response: httpx.Response) -> dict:
    """The answer's JSON object; {} for anything else (a proxy's HTML page)."""
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _refusal(status_code: int, data: dict) -> DeviceFlowError:
    """Studio's error name, uppercased, or STUDIO_ERROR for an answer without one."""
    error = data.get("error")
    if isinstance(error, str) and error:
        return DeviceFlowError(error.upper(), f"Studio refused the login ({error}, HTTP {status_code}).")
    return DeviceFlowError(STUDIO_ERROR, f"Studio answered HTTP {status_code} without a login code.")

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from __future__ import annotations

import os
from typing import Any, Dict, Optional

import httpx

from kirak.__version__ import __version__
from kirak.cli.deploy.client import STUDIO_UNREACHABLE, is_certificate_error, network_cause
from kirak.cli.update_notice import is_newer
from kirak.core.problems import ERROR, WARNING, Problem

SKIP_ENV_VAR = "KIRAK_SKIP_VERSION_CHECK"
STUDIO_VERSION_PATH = "/api/deploy/supported-version"
STUDIO_VERSION_UNKNOWN = "STUDIO_VERSION_UNKNOWN"
KIRAK_VERSION_MISMATCH = "KIRAK_VERSION_MISMATCH"
# A quick probe first; only when it cannot connect, a second one as patient as the deploy's own requests
_PROBE_TIMEOUT = 2
_RETRY_TIMEOUT = 30
_NOT_AFFECTED = "Nothing was deployed, and your live app is not affected."
# Studio's upload limit from its last version answer, read by the bundle check
_studio_limits: Dict[str, Any] = {}


class StudioRefusal(Exception):
    """Studio answered with its own error code: it was reached, and takes no deploy now."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class StudioUnreachable(Exception):
    """No connection to Studio could be made (refused, DNS, TLS, a timeout)."""

    def __init__(self, cause: httpx.TransportError) -> None:
        super().__init__(network_cause(cause))
        self.bad_certificate = is_certificate_error(cause)


def _refusal(response: httpx.Response) -> Optional[StudioRefusal]:
    try:
        data = response.json()
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("error"), str):
        return None
    return StudioRefusal(data["error"], data.get("message") or data["error"])


async def fetch_studio_version(studio_url: str, client: httpx.AsyncClient,
                               timeout: float = _PROBE_TIMEOUT) -> Optional[str]:
    """The Kirak version Studio deploys, or None when its answer does not say. Raises StudioRefusal
    when Studio answers with its own error code (e.g. STUDIO_UNAVAILABLE: its toolchain cannot run),
    StudioUnreachable when it cannot be reached."""
    try:
        response = await client.get(studio_url + STUDIO_VERSION_PATH, timeout=timeout, follow_redirects=True)
    except httpx.UnsupportedProtocol:  # a TransportError, but no network failure: the URL has no http(s)://
        return None
    except httpx.TransportError as exc:  # no answer at all
        raise StudioUnreachable(exc) from exc
    except Exception:  # an answer that cannot be read: too many redirects, a bad encoding
        return None
    if response.status_code >= 400:
        refusal = _refusal(response)
        if refusal is not None:
            raise refusal
        return None
    try:
        data = response.json()["data"]
        _studio_limits.clear()
        _studio_limits.update({key: data[key] for key in ("max_upload_bytes",) if key in data})
        return data["kirak_version"]
    except Exception:
        return None


def studio_upload_limit() -> Optional[int]:
    """The upload limit Studio named in its last version answer, None when it named none."""
    limit = _studio_limits.get("max_upload_bytes")
    return limit if isinstance(limit, int) and limit > 0 else None


async def _studio_version(studio_url: str, client: httpx.AsyncClient) -> Optional[str]:
    """fetch_studio_version, asked once more, patiently, when the quick probe could not connect: a slow network
    must not stop a deploy, a Studio out of reach must stop it before anything is built."""
    try:
        return await fetch_studio_version(studio_url, client)
    except StudioUnreachable:
        return await fetch_studio_version(studio_url, client, timeout=_RETRY_TIMEOUT)


def _mismatch(supported: str) -> Problem:
    """Studio deploys exactly one Kirak version: advice by direction, always pinning Studio's version (PyPI's newest
    may be ahead of it). The install command is an example: uv, pipx and poetry users have their own."""
    install = f"pip install kirak=={supported}"
    if is_newer(supported, __version__):
        return Problem(ERROR, KIRAK_VERSION_MISMATCH,
                       f"Studio deploys Kirak {supported}; this CLI is the older {__version__}.",
                       hint=f"Install Kirak {supported} (e.g. {install}), then run kirak upgrade --apply to bring "
                            "the project to it.",
                       next=install)
    return Problem(ERROR, KIRAK_VERSION_MISMATCH,
                   f"Studio deploys Kirak {supported}; this CLI is the newer {__version__}.",
                   hint=f"Install Kirak {supported} (e.g. {install}). If kirak.json's kirak_version is newer than "
                        f"{supported}, the project files were written for a newer Kirak: deploy them once Studio "
                        "runs it.",
                   next=install)


async def check_studio_version(studio_url: str, client: httpx.AsyncClient) -> Optional[Problem]:
    """Studio accepts only a bundle built for its own Kirak version, so a different CLI version
    would be refused after upload. A Studio out of reach stops the deploy here; one whose answer does not
    name its version is a warning: the deploy may then be refused on upload."""
    if os.environ.get(SKIP_ENV_VAR):
        return None
    try:
        supported = await _studio_version(studio_url, client)
    except StudioRefusal as refusal:
        return Problem(ERROR, refusal.code, f"Studio cannot take a deploy now: {refusal}",
                       hint=f"{_NOT_AFFECTED} Run `kirak deploy` again later.")
    except StudioUnreachable as exc:
        if exc.bad_certificate:
            return Problem(ERROR, STUDIO_UNREACHABLE, f"Kirak Studio cannot be reached: {exc}.",
                           hint=f"{_NOT_AFFECTED} Check this computer's date and time. Behind a company proxy or an "
                                "antivirus that inspects HTTPS, set SSL_CERT_FILE to its certificate file (PEM). "
                                "Then run `kirak deploy` again.",
                           next="kirak deploy")
        return Problem(ERROR, STUDIO_UNREACHABLE, f"Kirak Studio cannot be reached right now ({exc}).",
                       hint=f"{_NOT_AFFECTED} Check the connection, then run `kirak deploy` again.",
                       next="kirak deploy")
    if supported is None:
        return Problem(WARNING, STUDIO_VERSION_UNKNOWN,
                       "Could not reach Studio to check the Kirak version; the deploy may be refused")
    if supported == __version__:
        return None
    return _mismatch(supported)

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
The one unclaimed preview a machine may have.

A deploy without a login makes a preview that lives one hour. Until it is claimed, or its hour is up, a deploy
without a login from another folder is refused with that preview's claim link. The record sits next to the
login (token_store), owner-only:

    preview.json  {studio_url, project_id, folder, claim_url, expires_at (ISO, Studio's), claim_token}

A login ends it: a logged-in deploy is never limited by it.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from kirak.cli.auth.token_store import config_file, write_private_file
from kirak.cli.deploy.client import NOT_LOGGED_IN, PROJECT_NOT_FOUND, ClaimTokenAuth, K1Error, studio_request
from kirak.cli.deploy.errors import CLAIMED

FILE_NAME = "preview.json"


def _path() -> Path:
    return config_file(FILE_NAME)


def _same_folder(a: str, b: Path) -> bool:
    try:
        return Path(a).resolve() == b.resolve()
    except OSError:
        return False


def _expired(expires_at: object, now: datetime) -> bool:
    if not isinstance(expires_at, str):
        return True
    try:
        until = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except ValueError:
        return True
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    return now >= until


def remember(studio_url: str, project_id: str, folder: Path, claim_url: Optional[str],
             expires_at: Optional[str], claim_token: Optional[str] = None) -> None:
    """The preview a deploy without a login just made. `claim_token` lets pending() ask Studio about it, also once
    its folder is moved or deleted."""
    write_private_file(_path(), json.dumps({"studio_url": studio_url, "project_id": project_id,
                                            "folder": str(folder.resolve()), "claim_url": claim_url,
                                            "expires_at": expires_at, "claim_token": claim_token}))


def _is_over(record: dict, studio_url: str, on_request: Optional[Callable[[], None]]) -> bool:
    """Whether Studio says the preview was claimed or is gone. Its deploy log is the read that takes a claim token;
    any other answer, or none, leaves the preview pending."""
    token = record.get("claim_token")
    if not token:
        return False
    if on_request is not None:
        on_request()
    try:
        studio_request("GET", f"/api/deploy/projects/{record.get('project_id')}/logs", ClaimTokenAuth(token),
                       studio_url=studio_url)
    except K1Error as exc:
        return exc.code == PROJECT_NOT_FOUND or (exc.code == NOT_LOGGED_IN and exc.extra.get("reason") == CLAIMED)
    return False


def _record() -> Optional[dict]:
    path = _path()
    if not path.exists():
        return None
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def pending(studio_url: str, folder: Path, now: Optional[datetime] = None,
            on_request: Optional[Callable[[], None]] = None) -> Optional[dict]:
    """Another folder's preview on this Studio that is still in its hour and unclaimed; None otherwise. The record
    of one that expired or was claimed is removed. `on_request` is called before Studio is asked, if it is."""
    record = _record()
    if record is None or record.get("studio_url", "").rstrip("/") != studio_url.rstrip("/"):
        return None
    if _expired(record.get("expires_at"), now or datetime.now(timezone.utc)):
        forget()
        return None
    if _same_folder(str(record.get("folder", "")), folder):
        return None
    if _is_over(record, studio_url, on_request):
        forget()
        return None
    return record


def forget(folder: Optional[Path] = None) -> None:
    """The preview was claimed, expired, or this machine logged in. With `folder`, only that folder's: another may
    have made one since."""
    if folder is not None:
        record = _record()
        if record is not None and not _same_folder(str(record.get("folder", "")), folder):
            return
    _path().unlink(missing_ok=True)


# -- the login a claim approves --------------------------------------------------------------------------------

CLAIM_PURPOSE = "claim"
DEVICE_PARAM = "device"


def start_claim_login(studio_url: str) -> Optional[str]:
    """Start the device login the claim page approves, and keep it here: its user code for the claim link, or None
    when Studio could not start one (the preview is still made; `kirak login` then logs in)."""
    from kirak.cli.auth.device_flow import DeviceFlowError, initiate_device_flow, keep_device_code

    try:
        state = initiate_device_flow(studio_url, purpose=CLAIM_PURPOSE)
    except DeviceFlowError:
        return None
    keep_device_code(state, studio_url)
    return state.user_code


def with_login(claim_url: Optional[str], user_code: Optional[str]) -> Optional[str]:
    """The claim link that also logs this machine in once the claimer agrees."""
    if not claim_url or not user_code:
        return claim_url
    from urllib.parse import quote

    joiner = "&" if "?" in claim_url else "?"
    return f"{claim_url}{joiner}{DEVICE_PARAM}={quote(user_code)}"


def finish_claim_login(studio_url: str, on_request: Optional[Callable[[], None]] = None) -> Optional[str]:
    """The login a claim approved for this machine, stored: its token, or None while there is none yet. `on_request`
    is called before Studio is asked, which it is only for a kept login that has not expired."""
    from kirak.cli.auth.device_flow import kept_device_code, poll_kept_once
    from kirak.cli.auth.token_store import store_token

    kept = kept_device_code(studio_url)
    if on_request is not None and kept is not None and kept.expires_in > 0:
        on_request()
    approved = poll_kept_once(studio_url)
    if approved is None:
        return None
    store_token(approved.token, studio_url, approved.email)
    forget()
    return approved.token

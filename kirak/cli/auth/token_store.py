# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

try:
    import keyring
    import keyring.errors
except ImportError:
    keyring = None  # type: ignore[assignment]

SERVICE_NAME = "kirak"
API_KEY_ENV = "KIRAK_API_KEY"
ACCOUNT_NAME = "session_token"
# Plain http is allowed only here: the token never leaves this machine on such a URL
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1"})
_DEVICE_CODE_FILE = "device_code.json"
_DEVICE_CODE_KEYS = {"device_code": str, "user_code": str, "verification_uri": str, "interval": int,
                     "expires_at": (int, float)}


def _config_path() -> Path:
    if os.name == "nt":
        base = os.environ.get("APPDATA") or str(Path.home())
        return Path(base) / "kirak" / "credentials.json"
    return Path.home() / ".config" / "kirak" / "credentials.json"


def check_studio_url(studio_url: str) -> None:
    """Refuse a Studio URL that would send the bearer token in clear text."""
    parts = urlsplit(studio_url)
    if parts.scheme == "https" and parts.hostname:
        return
    if parts.scheme == "http" and parts.hostname in _LOCAL_HOSTS:
        return
    raise ValueError(
        f"Studio URL must use https:// (http:// is allowed only for localhost and 127.0.0.1): {studio_url}"
    )


def _same_host(a: str, b: str) -> bool:
    return a.rstrip("/") == b.rstrip("/")


def _parse_record(raw: str) -> Optional[dict]:
    try:
        record = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(record, dict) or not isinstance(record.get("token"), str):
        return None
    return record


def config_file(name: str) -> Path:
    """A file of this machine's Kirak config, next to the stored login."""
    return _config_path().with_name(name)


def write_private_file(path: Path, text: str) -> None:
    """Create the file owner-only from the start: a chmod after the write leaves a window.
    A failure is raised, never answered with a looser file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def store_token(token: str, studio_url: str, email: Optional[str] = None) -> None:
    """Store the login; `email` is the account's, when Studio named it at login."""
    check_studio_url(studio_url)
    record = json.dumps({"token": token, "studio_url": studio_url, **({"email": email} if email else {})})
    if keyring is not None:
        try:
            keyring.set_password(SERVICE_NAME, ACCOUNT_NAME, record)
            return
        except Exception:
            pass
    write_private_file(_config_path(), record)


def session_expired_message() -> str:
    """What to tell the user when the deploy service refuses the token get_token() returned."""
    if os.environ.get(API_KEY_ENV):
        return f"{API_KEY_ENV} was refused: it is revoked or expired. Set a valid key, or unset it and run `kirak login`."
    return "Session expired. Run `kirak login` to re-authenticate."


def _stored_record() -> Optional[dict]:
    if keyring is not None:
        try:
            raw = keyring.get_password(SERVICE_NAME, ACCOUNT_NAME)
            record = _parse_record(raw) if raw else None
            if record:
                return record
        except Exception:
            pass
    try:
        path = _config_path()
        if path.exists():
            return _parse_record(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return None


def get_token(studio_url: str) -> Optional[str]:
    """The token for studio_url: the stored login only if it was issued by that host."""
    api_key = os.environ.get(API_KEY_ENV)
    if api_key:
        return api_key
    return get_stored_token(studio_url)


def get_stored_email(studio_url: str) -> Optional[str]:
    """The account of the stored login for studio_url, when Studio named it at login."""
    check_studio_url(studio_url)
    record = _stored_record()
    if record and _same_host(record.get("studio_url", ""), studio_url):
        return record.get("email") or None
    return None


def get_stored_token(studio_url: str) -> Optional[str]:
    """The stored login for studio_url, whether or not KIRAK_API_KEY overrides it."""
    check_studio_url(studio_url)
    record = _stored_record()
    if record and _same_host(record.get("studio_url", ""), studio_url):
        return record["token"]
    return None


def is_other_studio_login(studio_url: str) -> bool:
    """Whether the stored login was issued by a Studio other than studio_url."""
    record = _stored_record()
    stored_url = record.get("studio_url", "") if record else ""
    return bool(stored_url) and not _same_host(stored_url, studio_url)


def _device_code_path() -> Path:
    return _config_path().with_name(_DEVICE_CODE_FILE)


def store_device_code(record: dict, studio_url: str) -> None:
    """Keep a started device login for studio_url. Owner-only, like the credentials file: until it expires, the
    device code turns into a login once the user approves it."""
    check_studio_url(studio_url)
    write_private_file(_device_code_path(), json.dumps({**record, "studio_url": studio_url}))


def load_device_code(studio_url: str) -> Optional[dict]:
    """The kept device login for studio_url; None when there is none, it is another Studio's, or it is unreadable."""
    check_studio_url(studio_url)
    path = _device_code_path()
    if not path.exists():
        return None
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None
    if not isinstance(record, dict) or not _same_host(str(record.get("studio_url", "")), studio_url):
        return None
    if not all(isinstance(record.get(key), kind) for key, kind in _DEVICE_CODE_KEYS.items()):
        return None
    return record


def clear_device_code() -> None:
    _device_code_path().unlink(missing_ok=True)


def clear_token() -> None:
    if keyring is not None:
        try:
            keyring.delete_password(SERVICE_NAME, ACCOUNT_NAME)
        except Exception:
            pass
    try:
        _config_path().unlink(missing_ok=True)
    except Exception:
        pass

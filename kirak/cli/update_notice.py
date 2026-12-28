# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
The CLI's notice that a newer Kirak is out. Only the `kirak` command checks: the runtime (the app's
own process) never makes this request.

    kirak <command>
      |
      +-- start_refresh(): the cache is older than a day -> a detached
      |   `python -m kirak.cli.update_notice --refresh` fetches releases.json (PyPI when it cannot
      |   be read) and writes the cache; the command never waits for it
      +-- the command runs
      +-- show_notice(): from the cache only, on stderr (`kirak run`: once, before it serves)

A routine notice (a newer release) is not shown with KIRAK_SKIP_VERSION_CHECK, in CI, with
KIRAK_NO_INPUT or when stderr is not a terminal. A security notice is always shown: developers
must hear of a security fix. With --json there is no text: the envelope's `update_available`
carries the same facts.

The request is a plain GET: no query string, no install id, nothing about the project.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from kirak.__version__ import __version__

RELEASES_URL = "https://kirak.io/releases.json"
PYPI_URL = "https://pypi.org/pypi/kirak/json"
SKIP_ENV_VAR = "KIRAK_SKIP_VERSION_CHECK"
NO_INPUT_ENV = "KIRAK_NO_INPUT"
CI_ENV = "CI"
CACHE_TTL = 86400
REFRESH_FLAG = "--refresh"
UPGRADE_HINT = "Upgrade: pip install -U kirak, then run kirak upgrade --apply in each project."
# The fetch runs in its own process, so it can wait longer than a command would
_FETCH_TIMEOUT = 10
_TRUE = ("1", "true", "yes", "on")
# Kirak releases are X.Y.Z; a source or pre-release build is never compared. Not kirak.upgrade's
# parse_version: that module loads the catalog, and every CLI run reads this cache.
_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")

_shown = False


def _parse(text: Any) -> Optional[Tuple[int, int, int]]:
    match = _VERSION_RE.match(text) if isinstance(text, str) else None
    if match is None:
        return None
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


def is_newer(version: Any, than: Any) -> bool:
    """True when both are X.Y.Z versions and `version` is the newer one."""
    left, right = _parse(version), _parse(than)
    return left is not None and right is not None and left > right


def _env_true(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _TRUE


def _cache_path() -> Path:
    """OSError when this process has no home folder, as for a folder that cannot be written."""
    appdata = os.environ.get("APPDATA") if os.name == "nt" else None
    if appdata:
        return Path(appdata) / "kirak" / "version_cache.json"
    try:
        home = Path.home()
    except RuntimeError as exc:
        raise OSError(f"No folder for the release cache: {exc}") from exc
    if os.name == "nt":
        return home / "kirak" / "version_cache.json"
    return home / ".config" / "kirak" / "version_cache.json"


def _read_cache() -> Dict[str, Any]:
    """The cache, or {} when there is none. A cache that cannot be read is no cache: the next refresh
    rewrites it, and a notice is never worth failing a command for."""
    try:
        data = json.loads(_cache_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_cache(data: Dict[str, Any]) -> None:
    path = _cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


# --- fetching (the refresh process) ---

def _get_json(url: str) -> Any:
    import urllib.request

    import httpx

    # The deploy's certificates (certifi, or SSL_CERT_FILE): urllib's Windows default can fail a valid server
    with urllib.request.urlopen(url, timeout=_FETCH_TIMEOUT, context=httpx.create_ssl_context()) as resp:
        return json.loads(resp.read())


def _from_releases_json(data: Any) -> Optional[Dict[str, Any]]:
    """The cache facts of kirak.io's releases.json; None when it does not name a latest version."""
    if not isinstance(data, dict) or _parse(data.get("latest")) is None:
        return None
    security: Dict[str, str] = {}
    releases = data.get("releases") if isinstance(data.get("releases"), dict) else {}
    for version, release in releases.items():
        if _parse(version) is None or not isinstance(release, dict) or release.get("severity") != "security":
            continue
        message = release.get("message")
        security[version] = message if isinstance(message, str) else ""
    return {
        "latest": data["latest"],
        "platform": data.get("platform") if _parse(data.get("platform")) else None,
        "minimum_supported": data.get("minimum_supported") if _parse(data.get("minimum_supported")) else None,
        "security": security,
    }


def _from_pypi(data: Any) -> Optional[Dict[str, Any]]:
    """The newest X.Y.Z release on PyPI that is not yanked; PyPI says nothing of security fixes."""
    releases = data.get("releases") if isinstance(data, dict) else None
    if not isinstance(releases, dict):
        return None
    candidates = []
    for version, files in releases.items():
        if _parse(version) is None or not isinstance(files, list) or not files:
            continue
        if all(isinstance(entry, dict) and entry.get("yanked") for entry in files):
            continue
        candidates.append(version)
    if not candidates:
        return None
    return {"latest": max(candidates, key=_parse), "platform": None, "minimum_supported": None, "security": {}}


def _fetch() -> Optional[Dict[str, Any]]:
    """releases.json, or PyPI when it cannot be read; None when neither answers."""
    for url, read in ((RELEASES_URL, _from_releases_json), (PYPI_URL, _from_pypi)):
        try:
            facts = read(_get_json(url))
        except (OSError, ValueError):
            continue
        if facts is not None:
            return facts
    return None


def refresh() -> None:
    """Fetch and cache the release facts. On failure the old facts stay: start_refresh already moved
    `checked_at`, so an offline machine tries again a day later, not on every command."""
    facts = _fetch()
    if facts is None:
        return
    _write_cache({**facts, "checked_at": time.time()})


def start_refresh() -> None:
    """Start a detached refresh when the cache is older than a day; return at once."""
    cache = _read_cache()
    checked_at = cache.get("checked_at")
    if isinstance(checked_at, (int, float)) and time.time() - checked_at < CACHE_TTL:
        return
    try:
        # Claimed first, so the many short commands an agent runs start one refresh, not one each
        _write_cache({**cache, "checked_at": time.time()})
        _spawn_refresh()
    except OSError:
        # No writable config folder or no process to start: the CLI works on, without a notice
        return


def _spawn_refresh() -> None:
    # Run from the cache folder: `-m` puts the working directory on sys.path, and a project's own
    # files (a json.py) must not be imported by it
    options: Dict[str, Any] = {
        "cwd": str(_cache_path().parent),
        "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        options["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        options["start_new_session"] = True
    subprocess.Popen([sys.executable, "-m", "kirak.cli.update_notice", REFRESH_FLAG], **options)


# --- telling the developer ---

def update_available(installed: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """What the cache says about a newer Kirak than `installed` (default: this one), for --json's
    `update_available`; None when there is nothing to say. A routine update is left out with
    KIRAK_SKIP_VERSION_CHECK; a security fix never is."""
    installed = installed or __version__
    cache = _read_cache()
    latest = cache.get("latest")
    security = cache.get("security") if isinstance(cache.get("security"), dict) else {}
    fixes: List[Dict[str, str]] = [
        {"version": version, "message": str(message)}
        for version, message in sorted(security.items(), key=lambda item: _parse(item[0]) or (0, 0, 0))
        if is_newer(version, installed)
    ]
    if not fixes and not is_newer(latest, installed):
        return None
    if not fixes and os.environ.get(SKIP_ENV_VAR):
        return None
    minimum = cache.get("minimum_supported")
    return {
        "installed": installed,
        "latest": latest if is_newer(latest, installed) else max((fix["version"] for fix in fixes), key=_parse),
        "security": fixes,
        "supported": not is_newer(minimum, installed),
        "platform": cache.get("platform"),
    }


def _stderr_is_terminal() -> bool:
    return sys.stderr is not None and sys.stderr.isatty()


def _quiet() -> bool:
    if os.environ.get(SKIP_ENV_VAR) or _env_true(CI_ENV) or _env_true(NO_INPUT_ENV):
        return True
    return not _stderr_is_terminal()


def notice_lines(update: Dict[str, Any]) -> Tuple[str, List[str]]:
    """The notice's text and its detail lines."""
    installed, latest = update["installed"], update["latest"]
    details = [f"Security fix in {fix['version']}" + (f": {fix['message']}" if fix["message"] else ".")
               for fix in update["security"]]
    if update["security"]:
        text = f"A newer Kirak fixes a security issue (installed: {installed}, latest: {latest})."
    elif not update["supported"]:
        text = f"Kirak {installed} is no longer supported; Kirak {latest} is available."
    else:
        text = f"Kirak {latest} is available (installed: {installed})."
    platform = update.get("platform")
    if platform and platform != latest:
        details.append(f"Kirak Studio deploys {platform}: install that version for kirak deploy.")
    details.append(UPGRADE_HINT)
    return text, details


def show_notice() -> None:
    """Print the notice on stderr, once per run."""
    global _shown
    if _shown:
        return
    update = update_available()
    if update is None or (not update["security"] and _quiet()):
        return
    from kirak.cli import output
    from kirak.core.redact import Redactor

    _shown = True
    text, details = notice_lines(update)
    output.echo(output.warn(text, *details), Redactor(), err=True)


if __name__ == "__main__" and sys.argv[1:] == [REFRESH_FLAG]:
    refresh()

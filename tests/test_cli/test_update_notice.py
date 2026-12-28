# SPDX-License-Identifier: Apache-2.0
"""The CLI's update notice: release facts cached, never fetched by a command, routine notices
quiet where nobody reads them, security notices always shown."""
import json
import socket
import subprocess
import sys
import time
from unittest.mock import MagicMock, patch

import pytest

from kirak.cli import update_notice as un

INSTALLED = "1.2.4"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in (un.SKIP_ENV_VAR, un.CI_ENV, un.NO_INPUT_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(un, "_shown", False)
    monkeypatch.setattr(un, "__version__", INSTALLED)
    monkeypatch.setattr(un, "_stderr_is_terminal", lambda: False)


@pytest.fixture
def tty(monkeypatch):
    monkeypatch.setattr(un, "_stderr_is_terminal", lambda: True)


def _cache(**facts):
    data = {"checked_at": time.time(), "latest": INSTALLED, "platform": None,
            "minimum_supported": None, "security": {}}
    data.update(facts)
    un._write_cache(data)


def _response(payload):
    resp = MagicMock()
    resp.read.return_value = json.dumps(payload).encode()
    resp.__enter__ = lambda s: s
    resp.__exit__ = MagicMock(return_value=False)
    return resp


def _pypi(*releases, yanked=()):
    return {"releases": {v: [{"yanked": v in yanked}] for v in releases}}


# --- versions ---

@pytest.mark.parametrize("version, than, newer", [
    ("1.10.0", "1.9.0", True),
    ("1.9.0", "1.10.0", False),
    ("1.2.4", "1.2.4", False),
    ("1.3.0rc1", "1.2.4", False),
    ("1.3.0", "1.2.4.dev0", False),
    (None, "1.2.4", False),
])
def test_versions_compare_as_numbers_and_only_x_y_z(version, than, newer):
    assert un.is_newer(version, than) is newer


# --- fetching ---

def test_releases_json_is_read_first_with_its_security_releases():
    payload = {"latest": "1.3.0", "platform": "1.2.5", "minimum_supported": "1.1.0",
               "releases": {"1.2.5": {"severity": "security", "message": "Fixes token checks."},
                            "1.3.0": {"severity": "update"}}}
    with patch("urllib.request.urlopen", return_value=_response(payload)) as opened:
        facts = un._fetch()
    assert opened.call_args.args[0] == un.RELEASES_URL
    assert facts == {"latest": "1.3.0", "platform": "1.2.5", "minimum_supported": "1.1.0",
                     "security": {"1.2.5": "Fixes token checks."}}


def test_pypi_is_the_fallback_and_skips_yanked_and_pre_releases():
    def answer(url, **_):
        if url == un.RELEASES_URL:
            raise OSError("kirak.io down")
        return _response(_pypi("1.2.4", "1.10.0", "1.11.0", "2.0.0rc1", yanked=("1.11.0",)))
    with patch("urllib.request.urlopen", side_effect=answer):
        facts = un._fetch()
    assert facts == {"latest": "1.10.0", "platform": None, "minimum_supported": None, "security": {}}


def test_a_failed_fetch_keeps_the_cached_facts():
    _cache(latest="1.3.0", checked_at=0)
    with patch("urllib.request.urlopen", side_effect=socket.timeout):
        un.refresh()
    assert un._read_cache()["latest"] == "1.3.0"


def test_a_refresh_writes_the_facts_and_the_time():
    with patch("urllib.request.urlopen", return_value=_response({"latest": "1.3.0"})):
        un.refresh()
    cache = un._read_cache()
    assert cache["latest"] == "1.3.0" and time.time() - cache["checked_at"] < 60


# --- refresh scheduling ---

def test_a_fresh_cache_starts_no_refresh():
    _cache()
    with patch("subprocess.Popen") as popen:
        un.start_refresh()
    popen.assert_not_called()


def test_a_stale_cache_starts_one_detached_refresh_and_claims_the_slot():
    _cache(latest="1.3.0", checked_at=0)
    with patch("subprocess.Popen") as popen, patch("urllib.request.urlopen") as opened:
        un.start_refresh()
        un.start_refresh()
    opened.assert_not_called()
    assert popen.call_count == 1
    args, options = popen.call_args
    assert args[0] == [sys.executable, "-m", "kirak.cli.update_notice", un.REFRESH_FLAG]
    assert options["cwd"] == str(un._cache_path().parent)
    cache = un._read_cache()
    assert cache["latest"] == "1.3.0" and time.time() - cache["checked_at"] < 60


def test_the_skip_variable_does_not_stop_the_refresh(monkeypatch):
    """Security notices need fresh facts even when routine notices are off."""
    monkeypatch.setenv(un.SKIP_ENV_VAR, "1")
    with patch("subprocess.Popen") as popen:
        un.start_refresh()
    popen.assert_called_once()


def test_no_process_to_start_is_no_error():
    with patch("subprocess.Popen", side_effect=OSError("no")):
        un.start_refresh()


# --- what is said ---

def test_nothing_to_say_when_current():
    _cache()
    assert un.update_available(INSTALLED) is None


def test_no_cache_is_nothing_to_say():
    assert un.update_available(INSTALLED) is None


def test_a_routine_update():
    _cache(latest="1.3.0", platform="1.3.0")
    assert un.update_available(INSTALLED) == {
        "installed": INSTALLED, "latest": "1.3.0", "security": [], "supported": True, "platform": "1.3.0"}


def test_a_security_fix_newer_than_the_installed_version():
    _cache(latest="1.3.0", security={"1.2.3": "old", "1.2.5": "Fixes token checks."})
    update = un.update_available(INSTALLED)
    assert update["security"] == [{"version": "1.2.5", "message": "Fixes token checks."}]


def test_below_the_minimum_supported_version():
    _cache(latest="1.3.0", minimum_supported="1.3.0")
    assert un.update_available(INSTALLED)["supported"] is False


def test_the_skip_variable_hides_routine_updates_only(monkeypatch):
    monkeypatch.setenv(un.SKIP_ENV_VAR, "1")
    _cache(latest="1.3.0")
    assert un.update_available(INSTALLED) is None
    _cache(latest="1.3.0", security={"1.2.5": "Fixes token checks."})
    assert un.update_available(INSTALLED)["security"]


def test_a_source_build_is_never_told_to_upgrade():
    _cache(latest="1.3.0", security={"1.2.5": "x"})
    assert un.update_available("1.2.4.dev0") is None


def test_notice_text_names_the_upgrade_path_and_the_platform():
    text, details = un.notice_lines({"installed": INSTALLED, "latest": "1.3.0", "security": [],
                                     "supported": True, "platform": "1.2.9"})
    assert text == "Kirak 1.3.0 is available (installed: 1.2.4)."
    assert details == ["Kirak Studio deploys 1.2.9: install that version for kirak deploy.", un.UPGRADE_HINT]


def test_security_notice_text():
    text, details = un.notice_lines({"installed": INSTALLED, "latest": "1.3.0", "supported": True,
                                     "platform": None, "security": [{"version": "1.2.5", "message": "Fixes it."}]})
    assert "security" in text and "1.2.4" in text and "1.3.0" in text
    assert details[0] == "Security fix in 1.2.5: Fixes it."


# --- showing it ---

def test_a_routine_notice_shows_on_a_terminal(tty, capsys):
    _cache(latest="1.3.0")
    un.show_notice()
    captured = capsys.readouterr()
    assert captured.out == "" and "Kirak 1.3.0 is available" in captured.err


def test_the_notice_shows_once_per_run(tty, capsys):
    _cache(latest="1.3.0")
    un.show_notice()
    un.show_notice()
    assert capsys.readouterr().err.count("is available") == 1


@pytest.mark.parametrize("variable", [un.SKIP_ENV_VAR, un.CI_ENV, un.NO_INPUT_ENV])
def test_a_routine_notice_is_quiet_where_nobody_reads_it(tty, capsys, monkeypatch, variable):
    monkeypatch.setenv(variable, "1")
    _cache(latest="1.3.0")
    un.show_notice()
    assert capsys.readouterr().err == ""


def test_a_routine_notice_is_quiet_off_a_terminal(capsys):
    _cache(latest="1.3.0")
    un.show_notice()
    assert capsys.readouterr().err == ""


def test_a_security_notice_is_always_shown(capsys, monkeypatch):
    for variable in (un.SKIP_ENV_VAR, un.CI_ENV, un.NO_INPUT_ENV):
        monkeypatch.setenv(variable, "1")
    _cache(latest="1.2.5", security={"1.2.5": "Fixes token checks."})
    un.show_notice()
    err = capsys.readouterr().err
    assert "security" in err and "Fixes token checks." in err


# --- the CLI ---

def _main(monkeypatch, argv):
    from kirak.cli import app

    monkeypatch.setattr(sys, "argv", ["kirak", *argv])
    with patch("subprocess.Popen"), pytest.raises(SystemExit):
        app.main()


def test_the_cli_shows_the_notice_after_the_command(tty, capsys, monkeypatch):
    _cache(latest="1.3.0")
    _main(monkeypatch, ["--version"])
    captured = capsys.readouterr()
    assert captured.out.startswith("kirak ") and "Kirak 1.3.0 is available" in captured.err


def test_json_output_has_no_notice_text_but_the_envelope_field(tty, capsys, monkeypatch):
    _cache(latest="1.2.5", security={"1.2.5": "Fixes token checks."})
    _main(monkeypatch, ["modules", "--json"])
    captured = capsys.readouterr()
    assert "security" not in captured.err
    envelope = json.loads(captured.out)
    assert envelope["update_available"]["security"] == [{"version": "1.2.5", "message": "Fixes token checks."}]


# The CLI in its own process, as conftest replaces _cache_path here
_NO_HOME = """
import os, sys
from pathlib import Path

def no_home():
    raise RuntimeError("Could not determine home directory.")

os.environ.pop("APPDATA", None)
Path.home = no_home
sys.argv = ["kirak", "validate", "--dir", sys.argv[1], "--json"]
from kirak.cli.app import main
main()
"""


def test_a_machine_without_a_home_folder_runs_the_command_without_a_notice(tmp_path):
    """Studio runs the CLI with a minimal environment: on Windows no APPDATA or USERPROFILE."""
    (tmp_path / "kirak.json").write_text('{"title": "x"}')
    ran = subprocess.run([sys.executable, "-c", _NO_HOME, str(tmp_path)], capture_output=True, text=True, timeout=60)

    assert "Traceback" not in ran.stderr
    envelope = json.loads(ran.stdout)
    assert envelope["command"] == "validate" and envelope["update_available"] is None

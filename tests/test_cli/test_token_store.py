# SPDX-License-Identifier: Apache-2.0
import json
import os
from unittest.mock import MagicMock, patch

import pytest

import kirak.cli.auth.token_store as ts

STUDIO = "https://studio.kirak.io"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("KIRAK_API_KEY", raising=False)


@pytest.fixture
def config_path(tmp_path, monkeypatch):
    path = tmp_path / "credentials.json"
    monkeypatch.setattr(ts, "_config_path", lambda: path)
    return path


def _no_keyring():
    mock = MagicMock()
    mock.get_password.side_effect = Exception("no keyring")
    mock.set_password.side_effect = Exception("no keyring")
    mock.delete_password.side_effect = Exception("no keyring")
    return mock


def test_get_token_returns_api_key_env(monkeypatch, config_path):
    monkeypatch.setenv("KIRAK_API_KEY", "env_key")
    with patch.object(ts, "keyring", _no_keyring()):
        assert ts.get_token(STUDIO) == "env_key"


def test_get_token_api_key_beats_keyring(monkeypatch, config_path):
    monkeypatch.setenv("KIRAK_API_KEY", "env_key")
    mock_kr = MagicMock()
    mock_kr.get_password.return_value = "keyring_token"
    with patch.object(ts, "keyring", mock_kr):
        assert ts.get_token(STUDIO) == "env_key"


def test_get_token_returns_none_when_nothing(config_path):
    with patch.object(ts, "keyring", _no_keyring()):
        assert ts.get_token(STUDIO) is None


def test_store_token_writes_file_on_keyring_failure(config_path):
    with patch.object(ts, "keyring", _no_keyring()):
        ts.store_token("mytoken", "https://studio.kirak.io")
    assert config_path.exists()
    data = json.loads(config_path.read_text())
    assert data["token"] == "mytoken"
    assert data["studio_url"] == "https://studio.kirak.io"


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions only")
def test_store_token_file_mode_0600(config_path):
    with patch.object(ts, "keyring", _no_keyring()):
        ts.store_token("mytoken", STUDIO)
    assert config_path.stat().st_mode & 0o777 == 0o600


def test_get_token_reads_from_file(config_path):
    config_path.write_text(json.dumps({"token": "file_token", "studio_url": STUDIO}))
    with patch.object(ts, "keyring", _no_keyring()):
        assert ts.get_token(STUDIO) == "file_token"


def test_clear_token_deletes_file(config_path):
    config_path.write_text(json.dumps({"token": "t"}))
    with patch.object(ts, "keyring", _no_keyring()):
        ts.clear_token()
    assert not config_path.exists()


def test_get_token_returns_none_after_clear(config_path):
    config_path.write_text(json.dumps({"token": "t"}))
    with patch.object(ts, "keyring", _no_keyring()):
        ts.clear_token()
        assert ts.get_token(STUDIO) is None


def test_get_token_returns_none_on_malformed_json(config_path):
    config_path.write_text("not json {{{")
    with patch.object(ts, "keyring", _no_keyring()):
        assert ts.get_token(STUDIO) is None


def test_store_get_round_trip_via_keyring(config_path):
    store = {}
    mock_kr = MagicMock()
    mock_kr.set_password.side_effect = lambda s, a, v: store.__setitem__((s, a), v)
    mock_kr.get_password.side_effect = lambda s, a: store.get((s, a))
    with patch.object(ts, "keyring", mock_kr):
        ts.store_token("roundtrip_token", STUDIO)
        assert ts.get_token(STUDIO) == "roundtrip_token"


def _memory_keyring():
    store = {}
    mock_kr = MagicMock()
    mock_kr.set_password.side_effect = lambda s, a, v: store.__setitem__((s, a), v)
    mock_kr.get_password.side_effect = lambda s, a: store.get((s, a))
    return mock_kr


def test_store_token_creates_file_with_0600_at_creation(config_path, monkeypatch):
    real_open = os.open
    modes = []

    def spy(path, flags, mode=0o777, *args, **kwargs):
        modes.append(mode)
        return real_open(path, flags, mode, *args, **kwargs)

    monkeypatch.setattr(ts.os, "open", spy)
    with patch.object(ts, "keyring", _no_keyring()):
        ts.store_token("mytoken", STUDIO)
    assert modes == [0o600]


def test_store_token_refuses_plaintext_fallback_without_private_file(config_path, monkeypatch):
    def deny(path, flags, mode=0o777, *args, **kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(ts.os, "open", deny)
    with patch.object(ts, "keyring", _no_keyring()):
        with pytest.raises(PermissionError):
            ts.store_token("mytoken", STUDIO)
    assert not config_path.exists()


@pytest.mark.parametrize("url", [STUDIO, "http://localhost:8000", "http://127.0.0.1:8000"])
def test_check_studio_url_accepts_https_and_local_http(url):
    ts.check_studio_url(url)


@pytest.mark.parametrize("url", [
    "http://studio.kirak.io",
    "http://localhost.attacker.example",
    "ftp://studio.kirak.io",
    "studio.kirak.io",
])
def test_check_studio_url_rejects_other_urls(url):
    with pytest.raises(ValueError):
        ts.check_studio_url(url)


def test_store_token_refuses_plain_http_remote_host(config_path):
    with patch.object(ts, "keyring", _no_keyring()):
        with pytest.raises(ValueError):
            ts.store_token("mytoken", "http://studio.kirak.io")
    assert not config_path.exists()


def test_get_token_does_not_release_token_to_another_host(config_path):
    with patch.object(ts, "keyring", _memory_keyring()):
        ts.store_token("mytoken", STUDIO)
        assert ts.get_token("https://attacker.example") is None
        assert ts.get_token(STUDIO) == "mytoken"


def test_get_token_from_file_requires_matching_host(config_path):
    config_path.write_text(json.dumps({"token": "file_token", "studio_url": STUDIO}))
    with patch.object(ts, "keyring", _no_keyring()):
        assert ts.get_token(STUDIO) == "file_token"
        assert ts.get_token("https://attacker.example") is None


def test_get_stored_token_ignores_the_api_key(config_path, monkeypatch):
    config_path.write_text(json.dumps({"token": "cli_token", "studio_url": STUDIO}))
    monkeypatch.setattr(ts, "keyring", None)
    monkeypatch.setenv("KIRAK_API_KEY", "the_api_key")

    assert ts.get_token(STUDIO) == "the_api_key"
    assert ts.get_stored_token(STUDIO) == "cli_token"
    assert ts.get_stored_token("https://other.example.com") is None


# ---- the device code a `kirak login --no-wait` keeps ----

_DEVICE = {"device_code": "dev_code", "user_code": "ABCD-1234", "verification_uri": f"{STUDIO}/auth/activate",
           "interval": 5, "expires_at": 1234.5}


def test_device_code_round_trip_beside_the_credentials(config_path):
    ts.store_device_code(_DEVICE, STUDIO)

    assert (config_path.parent / "device_code.json").exists()
    assert ts.load_device_code(STUDIO) == {**_DEVICE, "studio_url": STUDIO}
    ts.clear_device_code()
    assert ts.load_device_code(STUDIO) is None


def test_device_code_is_created_owner_only(config_path, monkeypatch):
    real_open = os.open
    modes = []

    def spy(path, flags, mode=0o777, *args, **kwargs):
        modes.append(mode)
        return real_open(path, flags, mode, *args, **kwargs)

    monkeypatch.setattr(ts.os, "open", spy)
    ts.store_device_code(_DEVICE, STUDIO)
    assert modes == [0o600]


def test_device_code_of_another_studio_is_not_used(config_path):
    ts.store_device_code(_DEVICE, STUDIO)
    assert ts.load_device_code("https://other.example.com") is None


@pytest.mark.parametrize("text", ["not json", "[]", json.dumps({"studio_url": STUDIO, "device_code": "x"})])
def test_unreadable_device_code_is_none(config_path, text):
    (config_path.parent / "device_code.json").write_text(text)
    assert ts.load_device_code(STUDIO) is None


def test_device_code_refuses_plain_http_remote_host(config_path):
    with pytest.raises(ValueError):
        ts.store_device_code(_DEVICE, "http://studio.example.com")
    assert not (config_path.parent / "device_code.json").exists()

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Tests for kirak/core/crypto.py: the v3 format, key ids, the keyring and AAD binding."""
import base64
import json
import logging
import os

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from kirak.core import crypto
from kirak.core.crypto import KEY_UNKNOWN, decrypt, encrypt, key_id, key_id_of
from kirak.core.exceptions import ConfigurationError, KirakException

KEY_A = b"A" * 32
KEY_B = b"B" * 32
AAD = "42:social"


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(crypto.KEYS_ENV, raising=False)
    monkeypatch.setenv(crypto.JWT_SECRET_ENV, "test-secret-key-must-be-at-least-32-bytes!!")
    monkeypatch.setattr(crypto, "_derived_key_warned", False)


@pytest.fixture
def keys_a(monkeypatch):
    monkeypatch.setenv(crypto.KEYS_ENV, _b64(KEY_A))


class TestFormat:
    def test_roundtrip(self, keys_a):
        data = {"access_token": "tok", "scope": ["email", "profile"]}
        assert decrypt(encrypt(data, aad=AAD), aad=AAD) == data

    def test_format_is_v3_with_key_id_and_nonce(self, keys_a):
        token = encrypt({"k": "v"}, aad=AAD)
        version, kid, nonce, ciphertext = token.split(":")
        assert version == "v3"
        assert kid == key_id(KEY_A) and len(kid) == 8
        assert len(base64.b64decode(nonce)) == 12
        assert base64.b64decode(ciphertext)

    def test_ciphertext_differs_each_call(self, keys_a):
        assert encrypt({"k": "v"}, aad=AAD) != encrypt({"k": "v"}, aad=AAD)

    def test_key_id_of_reads_the_stored_key_id(self, keys_a):
        assert key_id_of(encrypt({"k": "v"}, aad=AAD)) == key_id(KEY_A)
        assert key_id_of("") == ""

    def test_empty_token_is_no_value(self, keys_a):
        assert decrypt("", aad=AAD) == {}


class TestAadBinding:
    def test_other_row_does_not_decrypt(self, keys_a):
        token = encrypt({"s": "secret"}, aad="1:github:acc")
        with pytest.raises(KirakException) as ei:
            decrypt(token, aad="2:github:acc")
        assert ei.value.code == KEY_UNKNOWN

    def test_changed_connection_value_does_not_decrypt(self, keys_a):
        token = encrypt({"s": "secret"}, aad="1:hubspot:acc:{\"shop\":\"a\"}")
        with pytest.raises(KirakException):
            decrypt(token, aad="1:hubspot:acc:{\"shop\":\"b\"}")


class TestRefusals:
    def test_tampered_ciphertext_raises(self, keys_a):
        token = encrypt({"token": "secret"}, aad=AAD)
        with pytest.raises(KirakException) as ei:
            decrypt(token[:-3] + "AAA", aad=AAD)
        assert ei.value.code == KEY_UNKNOWN
        assert ei.value.status_code == 500

    def test_plain_json_raises(self, keys_a):
        with pytest.raises(KirakException):
            decrypt(json.dumps({"s": "planted"}), aad=AAD)

    def test_older_v2_format_raises(self, keys_a):
        with pytest.raises(KirakException) as ei:
            decrypt("v2:" + _b64(os.urandom(12)) + ":" + _b64(b"x" * 20), aad=AAD)
        assert ei.value.code == KEY_UNKNOWN

    def test_garbage_raises(self, keys_a):
        with pytest.raises(KirakException):
            decrypt("v3:not:valid:base64:data!!!", aad=AAD)


class TestKeyring:
    def test_first_key_encrypts(self, monkeypatch):
        monkeypatch.setenv(crypto.KEYS_ENV, f"{_b64(KEY_B)},{_b64(KEY_A)}")
        assert key_id_of(encrypt({"k": "v"}, aad=AAD)) == key_id(KEY_B)

    def test_rotation_old_values_still_decrypt(self, monkeypatch):
        monkeypatch.setenv(crypto.KEYS_ENV, _b64(KEY_A))
        old = encrypt({"token": "old"}, aad=AAD)
        monkeypatch.setenv(crypto.KEYS_ENV, f"{_b64(KEY_B)},{_b64(KEY_A)}")
        assert decrypt(old, aad=AAD) == {"token": "old"}
        assert key_id_of(encrypt({"token": "new"}, aad=AAD)) == key_id(KEY_B)

    def test_key_removed_before_rows_are_rotated_raises(self, monkeypatch):
        monkeypatch.setenv(crypto.KEYS_ENV, _b64(KEY_A))
        old = encrypt({"token": "old"}, aad=AAD)
        monkeypatch.setenv(crypto.KEYS_ENV, _b64(KEY_B))
        with pytest.raises(KirakException) as ei:
            decrypt(old, aad=AAD)
        assert ei.value.code == KEY_UNKNOWN

    @pytest.mark.parametrize("entry", [_b64(b"short"), _b64(KEY_A)[:-4], _b64(KEY_A + b"x")])
    def test_entry_that_is_not_32_bytes_is_refused(self, monkeypatch, entry):
        # A mistyped or truncated key used to be hashed into a different key silently.
        monkeypatch.setenv(crypto.KEYS_ENV, f"{_b64(KEY_B)},{entry}")
        with pytest.raises(ConfigurationError) as ei:
            encrypt({"k": "v"}, aad=AAD)
        assert "entry 2" in str(ei.value)

    @pytest.mark.parametrize("entry", ["not base64 !!!", _b64(KEY_A).replace("Q", "-")])
    def test_entry_that_is_not_base64_is_a_configuration_error(self, monkeypatch, entry):
        monkeypatch.setenv(crypto.KEYS_ENV, entry)
        with pytest.raises(ConfigurationError):
            encrypt({"k": "v"}, aad=AAD)

    def test_missing_padding_and_empty_entries_are_accepted(self, monkeypatch):
        monkeypatch.setenv(crypto.KEYS_ENV, f" {_b64(KEY_A).rstrip('=')} ,,")
        assert key_id_of(encrypt({"k": "v"}, aad=AAD)) == key_id(KEY_A)

    def test_check_keys_refuses_a_bad_keyring_and_allows_none(self, monkeypatch):
        crypto.check_keys()  # unset: the fallback, warned at first use
        monkeypatch.setenv(crypto.KEYS_ENV, _b64(b"short"))
        with pytest.raises(ConfigurationError):
            crypto.check_keys()


class TestFallback:
    def test_jwt_secret_derives_the_key(self):
        data = {"user_id": 99}
        assert decrypt(encrypt(data, aad="99"), aad="99") == data

    def test_fallback_logs_a_warning_once(self, caplog):
        with caplog.at_level(logging.WARNING, logger="kirak.core.crypto"):
            encrypt({"k": "v"}, aad=AAD)
            encrypt({"k": "v"}, aad=AAD)
        warnings = [r for r in caplog.records if crypto.KEYS_ENV in r.getMessage()]
        assert len(warnings) == 1

    def test_no_keys_and_no_jwt_secret_is_a_configuration_error(self, monkeypatch):
        monkeypatch.delenv(crypto.JWT_SECRET_ENV, raising=False)
        with pytest.raises(ConfigurationError):
            encrypt({"k": "v"}, aad=AAD)

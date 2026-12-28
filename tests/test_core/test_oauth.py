# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Tests for kirak/core/oauth.py: the signed state (with its optional extra fields) and the
stateless PKCE verifier."""
import base64
import json

import pytest

from kirak.core import oauth
from kirak.core.oauth import (
    OAUTH_STATE_COOKIE, STATE_TTL_MINUTES, derive_pkce_verifier, encode_oauth_state,
    verify_and_decode_oauth_state,
)

SECRET = "test-secret-key-must-be-at-least-32-bytes!!"


def _payload(state: str) -> dict:
    payload_b64 = state.split(".")[0]
    return json.loads(base64.urlsafe_b64decode(payload_b64 + "=" * (-len(payload_b64) % 4)))


class TestState:
    def test_round_trip(self):
        state = encode_oauth_state(SECRET, platform="ios", flow="signup", device_token="d1")
        params = verify_and_decode_oauth_state(state, SECRET)
        assert (params.platform, params.flow, params.device_token) == ("ios", "signup", "d1")
        assert params.csrf_token
        assert params.extra == {}

    def test_state_without_extra_has_the_social_login_format(self):
        keys = set(_payload(encode_oauth_state(SECRET)))
        assert keys == {"csrf", "exp", "p", "f"}

    def test_redirect_and_code_challenge_are_carried(self):
        state = encode_oauth_state(SECRET, redirect_to="https://app.example/cb", code_challenge="chal")
        params = verify_and_decode_oauth_state(state, SECRET)
        assert params.redirect_to == "https://app.example/cb"
        assert params.code_challenge == "chal"

    def test_extra_fields_come_back_as_given(self):
        extra = {"integration": "github", "user_id": 7}
        state = encode_oauth_state(SECRET, redirect_to="https://app.example/cb", extra=extra)
        assert verify_and_decode_oauth_state(state, SECRET).extra == extra

    def test_extra_is_signed(self):
        state = encode_oauth_state(SECRET, extra={"user_id": 7})
        payload_b64, sig = state.split(".")
        forged_payload = base64.urlsafe_b64encode(
            json.dumps({**_payload(state), "x": {"user_id": 8}}, separators=(",", ":"),
                       sort_keys=True).encode()).decode().rstrip("=")
        with pytest.raises(ValueError, match="signature"):
            verify_and_decode_oauth_state(f"{forged_payload}.{sig}", SECRET)

    def test_wrong_secret_is_refused(self):
        state = encode_oauth_state(SECRET)
        with pytest.raises(ValueError, match="signature"):
            verify_and_decode_oauth_state(state, "another-secret-of-at-least-32-bytes!!!!")

    def test_expired_state_is_refused(self, monkeypatch):
        monkeypatch.setattr(oauth, "STATE_TTL_MINUTES", -1)
        state = encode_oauth_state(SECRET)
        monkeypatch.setattr(oauth, "STATE_TTL_MINUTES", STATE_TTL_MINUTES)
        with pytest.raises(ValueError, match="expired"):
            verify_and_decode_oauth_state(state, SECRET)

    @pytest.mark.parametrize("state", ["", "no-dot-here", "a.b.c"])
    def test_malformed_state_is_refused(self, state):
        with pytest.raises(ValueError):
            verify_and_decode_oauth_state(state, SECRET)

    def test_cookie_name_is_unchanged(self):
        assert OAUTH_STATE_COOKIE == "kirak_oauth_state"


class TestPkceVerifier:
    def test_same_state_and_key_give_the_same_verifier(self):
        assert derive_pkce_verifier("key", "state-1") == derive_pkce_verifier("key", "state-1")

    def test_verifier_depends_on_state_and_key(self):
        base = derive_pkce_verifier("key", "state-1")
        assert derive_pkce_verifier("key", "state-2") != base
        assert derive_pkce_verifier("other", "state-1") != base

    def test_verifier_is_url_safe_without_padding(self):
        verifier = derive_pkce_verifier("key", "state-1")
        assert "=" not in verifier and "+" not in verifier and "/" not in verifier
        assert len(verifier) == 43  # 32 bytes, base64url, no padding

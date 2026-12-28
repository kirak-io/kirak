# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A PKCE sign-in by redirect sends the code_verifier at the callback. social-core keeps the verifier
in the session of the /login request, which is gone at the callback; the verifier is derived from Kirak's
signed state and a secret instead, so both requests get the same one."""
import base64
import hashlib
import re
from types import SimpleNamespace

import pytest

from kirak.auth.operations.social_login import _load_backend_class
from kirak.auth.social import FastAPIStrategy, KirakStorage
from kirak.auth.social.discovery import social_backends
from kirak.auth.social.pkce import PKCE_KEY_SETTING
from kirak.core.manifest import KirakManifest

STATE = "signed-state-token-1"
KEY = "a-secret-of-at-least-32-bytes-for-the-test!!"
NAME = "twitter-oauth2"


def _backend(name=NAME, state=STATE, key=KEY, session=None, **block):
    backend_cls = _load_backend_class(social_backends()[name].class_path)
    manifest = KirakManifest()
    manifest.auth.social = {name: {"client_id": "cid", **block}}
    session = {f"{name}_state": state, **(session or {})}
    override = {PKCE_KEY_SETTING: key} if key else {}
    strategy = FastAPIStrategy(storage_class=KirakStorage, get_data={"code": "c", "state": state}, session=session,
                               settings_override=override, kirak=SimpleNamespace(manifest=manifest))
    return backend_cls(strategy, redirect_uri="https://x.example/cb")


def _challenge_of(verifier):
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")


class TestLoginAndCallbackAgree:
    def test_the_verifier_sent_at_the_callback_matches_the_challenge_sent_at_login(self):
        challenge = _backend().auth_params(STATE)["code_challenge"]          # the /login request
        verifier = _backend().auth_complete_params(STATE)["code_verifier"]   # the callback: a new request
        assert verifier
        assert _challenge_of(verifier) == challenge

    @pytest.mark.parametrize("name", ["etsy", "kick", "openstreetmap-oauth2", "bitbucket-datacenter-oauth2"])
    def test_the_other_backends_that_do_pkce_by_default_agree(self, name):
        challenge = _backend(name).auth_params(STATE)["code_challenge"]
        assert _challenge_of(_backend(name).auth_complete_params(STATE)["code_verifier"]) == challenge

    @pytest.mark.parametrize("name", ["okta-openidconnect", "auth0_openidconnect", "oidc"])
    def test_an_openid_connect_backend_agrees_once_pkce_is_switched_on(self, name):
        """OpenID Connect backends do PKCE only when the app sets use_pkce. Their token request needs the
        provider's discovery document, so the two verifier methods are compared directly."""
        at_login = _backend(name, use_pkce=True).create_code_verifier()
        at_callback = _backend(name, use_pkce=True).get_code_verifier()
        assert at_login == at_callback
        assert _backend(name, use_pkce=True).setting("USE_PKCE", default=False) is True


class TestTheVerifier:
    def test_it_is_a_valid_rfc_7636_verifier(self):
        verifier = _backend().auth_complete_params(STATE)["code_verifier"]
        assert 43 <= len(verifier) <= 128
        assert re.fullmatch(r"[A-Za-z0-9\-._~]+", verifier)

    def test_another_state_gives_another_verifier(self):
        assert _backend(state="state-2").auth_complete_params("state-2")["code_verifier"] != \
            _backend().auth_complete_params(STATE)["code_verifier"]

    def test_another_key_gives_another_verifier(self):
        """Without the key a verifier cannot be computed from a state someone saw."""
        assert _backend(key="another-secret-of-at-least-32-bytes!!!").auth_complete_params(STATE)["code_verifier"] != \
            _backend().auth_complete_params(STATE)["code_verifier"]

    def test_without_the_key_it_fails_loudly(self):
        with pytest.raises(RuntimeError, match="PKCE"):
            _backend(key=None).auth_complete_params(STATE)


class TestMobile:
    def test_the_apps_own_verifier_is_used_when_the_session_has_one(self):
        backend = _backend(session={f"{NAME}_code_verifier": "the-apps-verifier-" + "x" * 30})
        assert backend.auth_complete_params(STATE)["code_verifier"] == "the-apps-verifier-" + "x" * 30


class TestWhichBackends:
    @pytest.mark.parametrize("name", ["twitter-oauth2", "okta-openidconnect", "twitch"])
    def test_pkce_backends_have_it(self, name):
        backend_cls = _load_backend_class(social_backends()[name].class_path)
        assert backend_cls.get_code_verifier.__qualname__.startswith("StatelessPkceVerifier")

    @pytest.mark.parametrize("name", ["github", "discord", "google-oauth2"])
    def test_other_backends_are_untouched(self, name):
        path = social_backends()[name].class_path
        backend_cls = _load_backend_class(path)
        assert backend_cls.__module__ + "." + backend_cls.__name__ == path

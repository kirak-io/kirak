# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""An OpenID Connect sign-in by redirect passes the nonce check. social-core remembers the nonce
it sends in storage that Kirak does not have; the nonce is derived from Kirak's signed state instead."""
import time
from types import SimpleNamespace

import pytest
from social_core.exceptions import AuthResponseError

from kirak.auth.operations.social_login import _load_backend_class
from kirak.auth.social import FastAPIStrategy, KirakStorage
from kirak.auth.social.discovery import social_backends
from kirak.core.manifest import KirakManifest

STATE = "signed-state-token-1"


def _backend(name="okta-openidconnect", state=STATE):
    backend_cls = _load_backend_class(social_backends()[name].class_path)
    manifest = KirakManifest()
    manifest.auth.social = {}
    strategy = FastAPIStrategy(storage_class=KirakStorage, get_data={"code": "c", "state": state}, session={},
                               kirak=SimpleNamespace(manifest=manifest))
    return backend_cls(strategy, redirect_uri="https://x.example/cb")


def _claims(nonce):
    now = int(time.time())
    claims = {"iss": "https://issuer.example", "sub": "u1", "aud": "client", "exp": now + 300, "iat": now}
    if nonce is not None:
        claims["nonce"] = nonce
    return claims


class TestNonceFromState:
    def test_one_state_gives_one_nonce(self):
        backend = _backend()
        assert backend.get_and_store_nonce("https://issuer.example", STATE) == \
            backend.get_and_store_nonce("https://issuer.example", STATE)

    def test_another_state_gives_another_nonce(self):
        backend = _backend()
        assert backend.get_and_store_nonce("u", STATE) != backend.get_and_store_nonce("u", "another-state")


class TestCallbackCheck:
    def test_the_nonce_sent_at_login_passes(self):
        backend = _backend()
        nonce = backend.get_and_store_nonce("https://issuer.example", STATE)
        backend.validate_claims(_claims(nonce))

    @pytest.mark.parametrize("nonce", ["not-the-nonce", "", None])
    def test_any_other_nonce_is_refused(self, nonce):
        with pytest.raises(AuthResponseError, match="could not be matched"):
            _backend().validate_claims(_claims(nonce))

    def test_a_nonce_of_another_sign_in_is_refused(self):
        other = _backend(state="another-state").get_and_store_nonce("u", "another-state")
        with pytest.raises(AuthResponseError, match="could not be matched"):
            _backend().validate_claims(_claims(other))

    def test_a_callback_without_state_is_refused(self):
        nonce = _backend().get_and_store_nonce("u", STATE)
        with pytest.raises(AuthResponseError, match="could not be matched"):
            _backend(state="").validate_claims(_claims(nonce))


class TestWhichBackends:
    @pytest.mark.parametrize("name", ["okta-openidconnect", "auth0_openidconnect", "oidc"])
    def test_every_openid_connect_backend_has_it(self, name):
        backend_cls = _load_backend_class(social_backends()[name].class_path)
        assert backend_cls.name == name
        assert backend_cls.get_and_store_nonce.__qualname__.startswith("StatelessNonce")

    @pytest.mark.parametrize("name", ["github", "google-oauth2", "discord"])
    def test_other_backends_are_untouched(self, name):
        path = social_backends()[name].class_path
        assert _load_backend_class(path).__module__ + "." + _load_backend_class(path).__name__ == path

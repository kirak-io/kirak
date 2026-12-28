# SPDX-License-Identifier: Apache-2.0
"""Backends that cannot start a sign-in without a setting of their own: a missing URL or
domain used to show up only at /login, as a 500."""
from types import SimpleNamespace

import pytest
import requests
from social_core.exceptions import AuthProviderError

from kirak.auth.social.credentials import credentials_problem, missing_settings, required_settings
from kirak.auth.social.discovery import find_backend, social_backends
from kirak.auth.social.settings import REQUIRED_BACKEND_SETTINGS, setting_prefix

CASES = [
    ("auth0", "domain"),
    ("auth0_openidconnect", "domain"),
    ("oidc", "oidc_endpoint"),
    ("cas", "oidc_endpoint"),
    ("eduid-staging", "oidc_endpoint"),
    ("ping", "oidc_endpoint"),
    ("vault", "oidc_endpoint"),
    ("github-enterprise", "url"),
    ("github-enterprise-org", "url"),
    ("github-enterprise-team", "url"),
    ("mediawiki", "mediawiki_url"),
    ("azuread-b2c-oauth2", "policy"),
]


@pytest.mark.parametrize("name,key", CASES)
def test_the_setting_is_required(name, key):
    backend = find_backend(name)
    assert key in required_settings(backend)
    assert missing_settings(backend, {"client_id": "c"}) == [key]
    assert missing_settings(backend, {"client_id": "c", key: "https://x.example"}) == []
    assert f"auth.social.{name}.{key}" in credentials_problem(backend, {"client_id": "c"}, {setting_prefix(name) + "SECRET": "s"})


def test_a_required_key_is_accepted_in_kirak_json():
    from kirak.auth.social.settings import backend_manifest_settings

    for name, key in CASES:
        keys, _ = backend_manifest_settings(find_backend(name))
        assert key in keys, name


def test_the_table_lists_nothing_else():
    assert sorted(REQUIRED_BACKEND_SETTINGS) == sorted({n for n, _ in CASES})


def _login_url(name, extra):
    """The login URL the backend builds with a client id and secret, offline, or the error it raises."""
    import socket
    from unittest.mock import patch

    from kirak.auth.operations.social_login import _load_backend_class
    from kirak.auth.social.strategy import FastAPIStrategy
    from kirak.auth.social.storage import KirakStorage
    from kirak.core.manifest import KirakManifest

    cls = _load_backend_class(social_backends()[name].class_path)
    manifest = KirakManifest()
    manifest.auth.social = {name: {"client_id": "x", **extra}}
    prefix = setting_prefix(name)
    strategy = FastAPIStrategy(storage_class=KirakStorage, session={f"{cls.name}_state": "s"},
                               kirak=SimpleNamespace(manifest=manifest), settings_override={prefix + "SECRET": "y"})
    backend = cls(strategy, redirect_uri="https://app.example/cb")
    with patch.object(socket, "getaddrinfo", side_effect=OSError("offline")):
        return backend.auth_url()


@pytest.mark.parametrize("name,key", CASES)
def test_the_backend_really_fails_without_it(name, key):
    """Guards the table against a social-core upgrade: without the setting the login URL cannot be built
    (or has 'None' in it); with it nothing but a network call can fail."""
    value = "https://idp.example" if key.endswith(("url", "endpoint")) else "idp.example"
    if key == "policy":
        value = "b2c_1_signin"
    try:
        without = _login_url(name, {})
    except Exception:
        without = None
    assert without is None or "None" in without, name
    try:
        _login_url(name, {key: value})
    except (OSError, requests.exceptions.ConnectionError, AuthProviderError):
        pass  # it got as far as calling the provider (discovery document, request token): the setting was used

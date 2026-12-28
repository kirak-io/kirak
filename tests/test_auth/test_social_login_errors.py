# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""/login says what is wrong instead of "Failed to initiate ... login": a missing setting is a
configuration error that names it, and a provider that fails or refuses the first call is a 502."""
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import requests
from social_core.exceptions import (
    AuthCanceled, AuthConfigurationError, AuthCredentialError, AuthException, AuthProviderError,
)

from kirak.auth.operations.social_login import _social_callback, _social_login
from kirak.core.oauth import encode_oauth_state
from kirak.core.manifest import KirakManifest


class _Config:
    jwt_secret_key = "test-secret-key-must-be-at-least-32-bytes!!"
    redirect_urls = []


def _auth(provider):
    return SimpleNamespace(logger=logging.getLogger("kirak.test"), config=_Config(), mount_path="/auth",
                           kirak=SimpleNamespace(manifest=KirakManifest(base_url="https://x.example")),
                           _enabled_providers={provider: "tests.fake.Backend"})


def _backend_raising(error):
    class Backend:
        name = "fake"

        def __init__(self, strategy, redirect_uri=None):
            pass

        def auth_url(self):
            raise error

    return Backend


async def _login(provider, error):
    with patch("kirak.auth.operations.social_login._load_backend_class", return_value=_backend_raising(error)):
        return await _social_login(_auth(provider), "users", {"provider": provider})


class TestMissingSetting:
    async def test_it_is_a_configuration_error_naming_the_setting(self):
        with pytest.raises(Exception) as ei:
            await _login("auth0", AuthConfigurationError(None, parameter="DOMAIN", code="missing_setting"))
        assert (ei.value.code, ei.value.status_code) == ("CONFIGURATION_ERROR", 500)
        assert "auth.social.auth0.domain" in ei.value.message
        assert ei.value.details["config_key"] == "auth.social.auth0.domain"

    async def test_a_missing_url_is_a_configuration_error_too(self):
        error = requests.exceptions.MissingSchema("Invalid URL 'None/.well-known/openid-configuration': No scheme supplied.")
        with pytest.raises(Exception) as ei:
            await _login("oidc", error)
        assert (ei.value.code, ei.value.status_code) == ("CONFIGURATION_ERROR", 500)
        assert "oidc" in ei.value.message
        assert "URL" in ei.value.message


class TestProviderFailure:
    @pytest.mark.parametrize("error", [
        requests.exceptions.HTTPError("401 Client Error: Unauthorized for url: https://api.example.com/oauth/request_token"),
        requests.exceptions.ConnectionError("Max retries exceeded"),
        requests.exceptions.Timeout("timed out"),
        AuthProviderError(None, "OpenID discovery error: No usable OpenID services found", code="connection_failed"),
    ])
    async def test_it_is_a_502_naming_the_provider(self, error):
        with pytest.raises(Exception) as ei:
            await _login("twitter", error)
        assert (ei.value.code, ei.value.status_code) == ("SOCIAL_PROVIDER_ERROR", 502)
        assert "twitter" in ei.value.message

    async def test_the_providers_own_text_is_not_returned(self):
        error = requests.exceptions.HTTPError("401 for url: https://api.example.com/oauth?oauth_consumer_key=SECRET-KEY")
        with pytest.raises(Exception) as ei:
            await _login("twitter", error)
        assert "SECRET-KEY" not in ei.value.message


class TestOtherErrors:
    async def test_anything_else_stays_a_generic_500(self):
        with pytest.raises(Exception) as ei:
            await _login("github", RuntimeError("something unexpected"))
        assert (ei.value.code, ei.value.status_code) == ("INTERNAL_ERROR", 500)
        assert "Failed to initiate github login" in ei.value.message


def _http_error(status):
    response = requests.Response()
    response.status_code = status
    return requests.exceptions.HTTPError(f"{status} Error for url: https://api.example.com/token?code=SECRET-CODE",
                                         response=response)


async def _callback(provider, error):
    class Backend:
        name = "fake"

        def __init__(self, strategy, redirect_uri=None):
            pass

        def auth_complete(self):
            raise error

    auth = _auth(provider)
    state = encode_oauth_state(secret=auth.config.jwt_secret_key)
    with patch("kirak.auth.operations.social_login._load_backend_class", return_value=Backend), \
            patch("kirak.auth.operations.social_login.use_once", AsyncMock(return_value=True)):
        return await _social_callback(auth, "users", {"provider": provider, "code": "c", "state": state,
                                                      "state_cookie": state})


class TestCallbackProviderFailure:
    @pytest.mark.parametrize("error", [
        requests.exceptions.ConnectionError("Max retries exceeded"),
        requests.exceptions.Timeout("timed out"),
        AuthProviderError(None, "Connection error: timed out", code="connection_failed"),
        AuthProviderError(None, code="unavailable", status_code=503),
        _http_error(500),
        _http_error(502),
    ])
    async def test_an_unreachable_or_failing_provider_is_a_502(self, error):
        with pytest.raises(Exception) as ei:
            await _callback("github", error)
        assert (ei.value.code, ei.value.status_code) == ("SOCIAL_PROVIDER_ERROR", 502)
        assert "github" in ei.value.message
        assert "SECRET-CODE" not in ei.value.message

    @pytest.mark.parametrize("error", [
        AuthCanceled(None),
        AuthCredentialError(None, code="credential_rejected"),
        AuthException(None, "bad code"),
        _http_error(404),
        RuntimeError("something unexpected"),
    ])
    async def test_a_refused_code_stays_a_401(self, error):
        with pytest.raises(Exception) as ei:
            await _callback("github", error)
        assert (ei.value.code, ei.value.status_code) == ("SOCIAL_AUTH_FAILED", 401)

    async def test_the_cause_is_logged(self, caplog):
        with caplog.at_level(logging.ERROR, logger="kirak.test"):
            with pytest.raises(Exception):
                await _callback("github", requests.exceptions.ConnectionError("Max retries exceeded"))
        assert "Max retries exceeded" in caplog.text

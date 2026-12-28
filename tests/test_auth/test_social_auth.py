# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Tests for social auth:
  - TikTokOAuth2 backend (auth params, user details, user data, get_user_id)
  - All social-core backends (correct names / state settings)
  - State session key regression (backend-specific key must be used, not "state")
  - Social login / callback operation input validation
"""
import logging
from typing import Any
from unittest.mock import MagicMock

import pytest

from kirak.auth.social.backends.tiktok import TikTokOAuth2
from social_core.backends.instagram import InstagramOAuth2
from kirak.auth.social.state import with_stateless_state
from kirak.auth.social.storage import KirakStorage
from kirak.auth.social.strategy import FastAPIStrategy
from kirak.core.exceptions import KirakException, ValidationError


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _strategy(settings=None, session=None, get_data=None):
    """FastAPIStrategy wired with TikTok credentials via settings_override."""
    return FastAPIStrategy(
        storage_class=KirakStorage,
        get_data=get_data or {},
        session=session or {},
        settings_override={
            "SOCIAL_AUTH_TIKTOK_KEY": "test-client-key",
            "SOCIAL_AUTH_TIKTOK_SECRET": "test-client-secret",
            **(settings or {}),
        },
    )


def _tiktok(session=None, get_data=None, settings=None):
    return TikTokOAuth2(_strategy(settings=settings, session=session, get_data=get_data))


# ---------------------------------------------------------------------------
# 1. TikTok backend -- class-level properties
# ---------------------------------------------------------------------------

class TestTikTokBackendProperties:
    def test_name(self):
        assert TikTokOAuth2.name == "tiktok"

    def test_state_parameter_true(self):
        assert TikTokOAuth2.STATE_PARAMETER is True

    def test_redirect_state_false(self):
        assert TikTokOAuth2.REDIRECT_STATE is False

    def test_scope_separator_is_comma(self):
        assert TikTokOAuth2.SCOPE_SEPARATOR == ","

    def test_default_scope_includes_user_info_basic(self):
        assert "user.info.basic" in TikTokOAuth2.DEFAULT_SCOPE

    def test_access_token_method_is_post(self):
        assert TikTokOAuth2.ACCESS_TOKEN_METHOD == "POST"

    def test_session_key_format(self):
        # The session must be pre-loaded under this key for validate_state() to pass
        assert f"{TikTokOAuth2.name}_state" == "tiktok_state"


# ---------------------------------------------------------------------------
# 2. TikTok auth_params -- uses client_key, not client_id
# ---------------------------------------------------------------------------

class TestTikTokAuthParams:
    def test_uses_client_key_not_client_id(self):
        backend = _tiktok()
        params = backend.auth_params(state="some-state")
        assert "client_key" in params
        assert "client_id" not in params

    def test_client_key_value(self):
        backend = _tiktok()
        params = backend.auth_params(state="s")
        assert params["client_key"] == "test-client-key"

    def test_includes_state_when_provided(self):
        backend = _tiktok()
        params = backend.auth_params(state="my-hmac-state")
        assert params["state"] == "my-hmac-state"

    def test_no_state_when_none(self):
        backend = _tiktok()
        params = backend.auth_params(state=None)
        assert "state" not in params

    def test_response_type_is_code(self):
        backend = _tiktok()
        params = backend.auth_params(state="s")
        assert params["response_type"] == "code"

    def test_includes_scope(self):
        backend = _tiktok()
        params = backend.auth_params(state="s")
        assert "scope" in params
        assert "user.info.basic" in params["scope"]

    def test_scope_is_comma_separated(self):
        backend = _tiktok(settings={
            "SOCIAL_AUTH_TIKTOK_SCOPE": ["user.info.basic", "video.upload"],
        })
        params = backend.auth_params(state="s")
        assert "," in params["scope"]

    def test_includes_redirect_uri(self):
        backend = _tiktok()
        params = backend.auth_params(state="s")
        assert "redirect_uri" in params


# ---------------------------------------------------------------------------
# 3. TikTok auth_complete_params -- token exchange body
# ---------------------------------------------------------------------------

class TestTikTokAuthCompleteParams:
    def test_uses_client_key_not_client_id(self):
        backend = _tiktok(get_data={"code": "auth-code", "state": "s"})
        params = backend.auth_complete_params(state="s")
        assert "client_key" in params
        assert "client_id" not in params

    def test_client_key_value(self):
        backend = _tiktok(get_data={"code": "auth-code", "state": "s"})
        params = backend.auth_complete_params(state="s")
        assert params["client_key"] == "test-client-key"

    def test_client_secret_included(self):
        backend = _tiktok(get_data={"code": "auth-code", "state": "s"})
        params = backend.auth_complete_params(state="s")
        assert params["client_secret"] == "test-client-secret"

    def test_grant_type_is_authorization_code(self):
        backend = _tiktok(get_data={"code": "auth-code", "state": "s"})
        params = backend.auth_complete_params(state="s")
        assert params["grant_type"] == "authorization_code"

    def test_code_from_request_data(self):
        backend = _tiktok(get_data={"code": "test-auth-code", "state": "s"})
        params = backend.auth_complete_params(state="s")
        assert params["code"] == "test-auth-code"

    def test_empty_code_when_not_in_data(self):
        backend = _tiktok()
        params = backend.auth_complete_params(state="s")
        assert params["code"] == ""

    def test_includes_redirect_uri(self):
        backend = _tiktok(get_data={"code": "c", "state": "s"})
        params = backend.auth_complete_params(state="s")
        assert "redirect_uri" in params


# ---------------------------------------------------------------------------
# 4. TikTok get_user_details -- pure data transformation
# ---------------------------------------------------------------------------

class TestTikTokGetUserDetails:
    def _details(self, response):
        return _tiktok().get_user_details(response)

    def test_no_email_is_made_up(self):
        """TikTok sends no email; auth.social.tiktok.allow_no_email creates the account without one."""
        details = self._details({"open_id": "abc123", "display_name": "Test"})
        assert details["email"] == ""

    def test_username_is_open_id(self):
        details = self._details({"open_id": "uid99", "display_name": "Test"})
        assert details["username"] == "uid99"

    def test_single_word_display_name(self):
        details = self._details({"open_id": "x", "display_name": "Madonna"})
        assert details["first_name"] == "Madonna"
        assert details["last_name"] == ""

    def test_two_word_display_name(self):
        details = self._details({"open_id": "x", "display_name": "John Doe"})
        assert details["first_name"] == "John"
        assert details["last_name"] == "Doe"

    def test_multi_word_display_name_last_name_is_remainder(self):
        details = self._details({"open_id": "x", "display_name": "Mary Jane Watson"})
        assert details["first_name"] == "Mary"
        assert details["last_name"] == "Jane Watson"

    def test_fullname_is_display_name(self):
        details = self._details({"open_id": "x", "display_name": "DJ Khaled"})
        assert details["fullname"] == "DJ Khaled"

    def test_avatar_url_passed_through(self):
        details = self._details({"open_id": "x", "display_name": "T", "avatar_url": "https://img/a.jpg"})
        assert details["avatar_url"] == "https://img/a.jpg"

    def test_missing_avatar_url_defaults_empty(self):
        details = self._details({"open_id": "x", "display_name": "T"})
        assert details["avatar_url"] == ""

    def test_open_id_in_details(self):
        details = self._details({"open_id": "myid", "display_name": "T"})
        assert details["open_id"] == "myid"


# ---------------------------------------------------------------------------
# 5. TikTok get_user_id
# ---------------------------------------------------------------------------

class TestTikTokGetUserId:
    def _uid(self, response, details=None):
        return _tiktok().get_user_id(details or {}, response)

    def test_returns_open_id_from_response(self):
        assert self._uid({"open_id": "response-uid"}) == "response-uid"

    def test_falls_back_to_details(self):
        assert self._uid({}, details={"open_id": "details-uid"}) == "details-uid"

    def test_response_takes_priority_over_details(self):
        assert self._uid({"open_id": "resp"}, details={"open_id": "det"}) == "resp"

    def test_none_when_both_missing(self):
        assert self._uid({}) is None


# ---------------------------------------------------------------------------
# 6. TikTok user_data -- HTTP layer mocked
# ---------------------------------------------------------------------------

class TestTikTokUserData:
    def test_returns_user_dict_on_success(self, monkeypatch):
        user = {"open_id": "uid1", "display_name": "Alice", "avatar_url": "https://img/a.jpg"}
        monkeypatch.setattr(
            TikTokOAuth2,
            "get_json",
            lambda self, url, **kw: {"data": {"user": user}, "error": {"code": "ok"}},
        )
        result = _tiktok().user_data("token-abc")
        assert result == user

    def test_raises_a_credential_error_on_error_code(self, monkeypatch):
        from social_core.exceptions import AuthCredentialError
        monkeypatch.setattr(
            TikTokOAuth2,
            "get_json",
            lambda self, url, **kw: {"data": {}, "error": {"code": "access_token_invalid", "message": "bad token"}},
        )
        with pytest.raises(AuthCredentialError):
            _tiktok().user_data("bad-token")

    def test_passes_bearer_token_header(self, monkeypatch):
        captured = {}
        user = {"open_id": "x", "display_name": "T"}
        def mock_get_json(self, url, **kwargs):
            captured["headers"] = kwargs.get("headers", {})
            return {"data": {"user": user}, "error": {"code": "ok"}}
        monkeypatch.setattr(TikTokOAuth2, "get_json", mock_get_json)
        _tiktok().user_data("my-access-token")
        assert captured["headers"].get("Authorization") == "Bearer my-access-token"

    def test_requests_correct_fields(self, monkeypatch):
        captured = {}
        user = {"open_id": "x", "display_name": "T"}
        def mock_get_json(self, url, **kwargs):
            captured["params"] = kwargs.get("params", {})
            return {"data": {"user": user}, "error": {"code": "ok"}}
        monkeypatch.setattr(TikTokOAuth2, "get_json", mock_get_json)
        _tiktok().user_data("tok")
        assert "open_id" in captured["params"].get("fields", "")


# ---------------------------------------------------------------------------
# 7. All social-core backends -- property contracts
# ---------------------------------------------------------------------------

_TEST_PROVIDERS = ["google-oauth2", "github", "apple-id", "facebook", "tiktok", "instagram"]


class TestAllBackendProperties:
    @pytest.fixture(params=_TEST_PROVIDERS)
    def backend_cls(self, request):
        from kirak.auth.social.discovery import social_backends
        from kirak.auth.operations.social_login import _load_backend_class
        return _load_backend_class(social_backends()[request.param].class_path)

    def test_state_parameter_is_true(self, backend_cls):
        assert backend_cls.STATE_PARAMETER is True

    def test_name_is_a_non_empty_string(self, backend_cls):
        assert isinstance(backend_cls.name, str) and backend_cls.name

    def test_catalog_key_matches_backend_name(self):
        # Each catalog key must equal the backend class's name attribute.
        from kirak.auth.social.discovery import social_backends
        from kirak.auth.operations.social_login import _load_backend_class
        backends = social_backends()
        for catalog_key in _TEST_PROVIDERS:
            cls = _load_backend_class(backends[catalog_key].class_path)
            assert cls.name == catalog_key


# ---------------------------------------------------------------------------
# 9. State session key regression
#
# The bug: strategy was pre-loaded with session={"state": hmac} but
# validate_state() reads session[f"{backend.name}_state"], so it got None
# and raised AuthStateMissing.
#
# The fix: use session={f"{backend.name}_state": hmac}.
#
# These tests prove that pre-loading the backend-specific key causes
# get_or_create_state() to return our HMAC state verbatim (no random
# replacement), which then makes validate_state() pass.
# ---------------------------------------------------------------------------

class TestStateSessionKeyFix:
    """Pre-loading the backend-specific session key must preserve the HMAC state."""

    def _state_for(self, backend_cls, extra_settings=None):
        """Create a strategy pre-loaded with the correct key and return get_or_create_state()."""
        session_key = f"{backend_cls.name}_state"
        strat = FastAPIStrategy(
            storage_class=KirakStorage,
            session={session_key: "my-hmac-state"},
            settings_override={
                "SOCIAL_AUTH_TIKTOK_KEY": "k",
                "SOCIAL_AUTH_TIKTOK_SECRET": "s",
                "SOCIAL_AUTH_GOOGLE_OAUTH2_KEY": "k",
                "SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET": "s",
                "SOCIAL_AUTH_GITHUB_KEY": "k",
                "SOCIAL_AUTH_GITHUB_SECRET": "s",
                "SOCIAL_AUTH_APPLE_ID_KEY": "k",
                "SOCIAL_AUTH_APPLE_ID_SECRET": "s",
                "SOCIAL_AUTH_APPLE_ID_CLIENT": "k",
                "SOCIAL_AUTH_APPLE_ID_TEAM": "k",
                "SOCIAL_AUTH_FACEBOOK_KEY": "k",
                "SOCIAL_AUTH_FACEBOOK_SECRET": "s",
                "SOCIAL_AUTH_INSTAGRAM_KEY": "k",
                "SOCIAL_AUTH_INSTAGRAM_SECRET": "s",
                **(extra_settings or {}),
            },
        )
        backend = with_stateless_state(backend_cls)(strat)
        return backend.get_or_create_state()

    def test_tiktok_preserves_hmac_state(self):
        assert self._state_for(TikTokOAuth2) == "my-hmac-state"

    def test_instagram_preserves_hmac_state(self):
        assert self._state_for(InstagramOAuth2) == "my-hmac-state"

    def test_google_preserves_hmac_state(self):
        from social_core.backends.google import GoogleOAuth2
        assert self._state_for(GoogleOAuth2) == "my-hmac-state"

    def test_github_preserves_hmac_state(self):
        from social_core.backends.github import GithubOAuth2
        assert self._state_for(GithubOAuth2) == "my-hmac-state"

    def test_apple_preserves_hmac_state(self):
        from social_core.backends.apple import AppleIdAuth
        assert self._state_for(AppleIdAuth) == "my-hmac-state"

    def test_facebook_preserves_hmac_state(self):
        from social_core.backends.facebook import FacebookOAuth2
        assert self._state_for(FacebookOAuth2) == "my-hmac-state"

    def test_wrong_key_generates_random_state(self):
        """Proves the original bug: session['state'] does NOT work."""
        strat = FastAPIStrategy(
            storage_class=KirakStorage,
            session={"state": "my-hmac-state"},  # wrong key -- the old bug
            settings_override={"SOCIAL_AUTH_TIKTOK_KEY": "k", "SOCIAL_AUTH_TIKTOK_SECRET": "s"},
        )
        backend = TikTokOAuth2(strat)
        state = backend.get_or_create_state()
        # With the wrong session key, social-core generates a fresh random state
        assert state != "my-hmac-state"

    def test_validate_state_passes_with_correct_key(self):
        """End-to-end: validate_state() passes when session and request data match."""
        session_key = f"{TikTokOAuth2.name}_state"
        strat = FastAPIStrategy(
            storage_class=KirakStorage,
            get_data={"code": "c", "state": "my-hmac-state"},
            session={session_key: "my-hmac-state"},
            settings_override={"SOCIAL_AUTH_TIKTOK_KEY": "k", "SOCIAL_AUTH_TIKTOK_SECRET": "s"},
        )
        backend = with_stateless_state(TikTokOAuth2)(strat)
        # validate_state() returns the state string on success, raises on failure
        result = backend.validate_state()
        assert result == "my-hmac-state"

    def test_validate_state_fails_with_wrong_key(self):
        """Proves the original bug: social-core finds no state in the session transaction."""
        from social_core.exceptions import AuthSessionError
        strat = FastAPIStrategy(
            storage_class=KirakStorage,
            get_data={"code": "c", "state": "my-hmac-state"},
            session={"state": "my-hmac-state"},  # wrong key
            settings_override={"SOCIAL_AUTH_TIKTOK_KEY": "k", "SOCIAL_AUTH_TIKTOK_SECRET": "s"},
        )
        backend = TikTokOAuth2(strat)
        with pytest.raises(AuthSessionError):
            backend.validate_state()

    def test_a_callback_state_other_than_the_login_state_is_refused(self):
        strat = FastAPIStrategy(
            storage_class=KirakStorage,
            get_data={"code": "c", "state": "another-state"},
            session={f"{TikTokOAuth2.name}_state": "my-hmac-state"},
            settings_override={"SOCIAL_AUTH_TIKTOK_KEY": "k", "SOCIAL_AUTH_TIKTOK_SECRET": "s"},
        )
        backend = with_stateless_state(TikTokOAuth2)(strat)
        from social_core.exceptions import AuthSessionError
        with pytest.raises(AuthSessionError) as ei:
            backend.validate_state()
        assert ei.value.code == "state_mismatch"


# ---------------------------------------------------------------------------
# 10. Social login operation -- input validation
# ---------------------------------------------------------------------------

class _MockConfig:
    jwt_secret_key = "test-secret-key-must-be-at-least-32-bytes!!"
    cookie_name = None
    cookie_domain = None
    access_token_expire_hours = 1


class _MockAuthWithConfig:
    def __init__(self):
        from kirak.auth.social.discovery import social_backends
        backends = social_backends()
        self.logger = logging.getLogger("kirak.test")
        self.config = _MockConfig()
        self.kirak = MagicMock()
        self._enabled_providers = {name: backends[name].class_path for name in _TEST_PROVIDERS}


class TestSocialLoginValidation:
    async def test_missing_provider_raises_validation_error(self):
        from kirak.auth.operations.social_login import _social_login
        auth = _MockAuthWithConfig()
        with pytest.raises(ValidationError):
            await _social_login(auth, "users", {})

    async def test_invalid_provider_raises_validation_error(self):
        from kirak.auth.operations.social_login import _social_login
        auth = _MockAuthWithConfig()
        with pytest.raises(ValidationError):
            await _social_login(auth, "users", {"provider": "myspace"})

    async def test_invalid_provider_error_message(self):
        from kirak.auth.operations.social_login import _social_login
        auth = _MockAuthWithConfig()
        with pytest.raises(ValidationError) as ei:
            await _social_login(auth, "users", {"provider": "myspace"})
        assert "myspace" in ei.value.message
        assert "not enabled" in ei.value.message

    async def test_missing_jwt_secret_raises_500(self):
        from kirak.auth.operations.social_login import _social_login
        auth = _MockAuthWithConfig()
        auth.config.jwt_secret_key = ""  # empty secret
        with pytest.raises(KirakException) as ei:
            await _social_login(auth, "users", {"provider": "google-oauth2"})
        assert ei.value.status_code == 500


class TestSocialCallbackValidation:
    async def test_missing_provider_raises_validation_error(self):
        from kirak.auth.operations.social_login import _social_callback
        auth = _MockAuthWithConfig()
        with pytest.raises(ValidationError):
            await _social_callback(auth, "users", {})

    async def test_missing_code_raises_validation_error(self):
        from kirak.auth.operations.social_login import _social_callback
        auth = _MockAuthWithConfig()
        with pytest.raises(ValidationError):
            await _social_callback(auth, "users", {"provider": "google-oauth2", "state": "s"})

    async def test_invalid_state_raises_validation_error(self):
        from kirak.auth.operations.social_login import _social_callback
        auth = _MockAuthWithConfig()
        with pytest.raises(ValidationError):
            await _social_callback(auth, "users", {
                "provider": "google-oauth2",
                "code": "mycode",
                "state": "not-a-valid-hmac-state",
            })

    async def test_invalid_provider_raises_validation_error(self):
        from kirak.auth.operations.social_login import _social_callback
        from kirak.core.oauth import encode_oauth_state
        auth = _MockAuthWithConfig()
        valid_state = encode_oauth_state(secret=auth.config.jwt_secret_key)
        with pytest.raises(ValidationError):
            await _social_callback(auth, "users", {
                "provider": "myspace",
                "code": "mycode",
                "state": valid_state,
            })

    async def test_tiktok_callback_invalid_state_raises_validation_error(self):
        from kirak.auth.operations.social_login import _social_callback
        auth = _MockAuthWithConfig()
        with pytest.raises(ValidationError):
            await _social_callback(auth, "users", {
                "provider": "tiktok",
                "code": "mycode",
                "state": "garbage",
            })

    async def test_instagram_callback_invalid_state_raises_validation_error(self):
        from kirak.auth.operations.social_login import _social_callback
        auth = _MockAuthWithConfig()
        with pytest.raises(ValidationError):
            await _social_callback(auth, "users", {
                "provider": "instagram",
                "code": "mycode",
                "state": "garbage",
            })


# ---------------------------------------------------------------------------
# 11. Social secret env vars reach the backend
# ---------------------------------------------------------------------------

def _kirak_with_social(**social):
    from kirak.core.manifest import KirakManifest

    class _K:
        manifest = KirakManifest(base_url="http://localhost:8000")

    _K.manifest.auth.social = dict(social)
    return _K()


class TestEnvMapCredentialNames:
    """SOCIAL_AUTH_*_SECRET env vars must reach the OAuth backend."""

    def test_facebook_client_secret_reaches_backend(self, monkeypatch):
        monkeypatch.setenv("SOCIAL_AUTH_FACEBOOK_SECRET", "fb-secret")
        strat = FastAPIStrategy(storage_class=KirakStorage, kirak=_kirak_with_social(facebook={"client_id": "fb-id"}))
        assert strat.get_setting("SOCIAL_AUTH_FACEBOOK_KEY") == "fb-id"
        assert strat.get_setting("SOCIAL_AUTH_FACEBOOK_SECRET") == "fb-secret"

    def test_instagram_client_secret_reaches_backend(self, monkeypatch):
        monkeypatch.setenv("SOCIAL_AUTH_INSTAGRAM_SECRET", "ig-secret")
        strat = FastAPIStrategy(storage_class=KirakStorage, kirak=_kirak_with_social(instagram={"client_id": "ig-id"}))
        assert strat.get_setting("SOCIAL_AUTH_INSTAGRAM_KEY") == "ig-id"
        assert strat.get_setting("SOCIAL_AUTH_INSTAGRAM_SECRET") == "ig-secret"

    def test_facebook_app_secret_name_has_no_effect(self, monkeypatch):
        # Old wrong var names -- must NOT be picked up by the strategy
        monkeypatch.delenv("SOCIAL_AUTH_FACEBOOK_SECRET", raising=False)
        monkeypatch.setenv("KIRAK_AUTH_FACEBOOK_APP_SECRET", "wrong-var")
        strat = FastAPIStrategy(storage_class=KirakStorage)
        with pytest.raises(KeyError):
            strat.get_setting("SOCIAL_AUTH_FACEBOOK_SECRET")

    def test_instagram_app_secret_name_has_no_effect(self, monkeypatch):
        # Old wrong var names -- must NOT be picked up by the strategy
        monkeypatch.delenv("SOCIAL_AUTH_INSTAGRAM_SECRET", raising=False)
        monkeypatch.setenv("KIRAK_AUTH_INSTAGRAM_APP_SECRET", "wrong-var")
        strat = FastAPIStrategy(storage_class=KirakStorage)
        with pytest.raises(KeyError):
            strat.get_setting("SOCIAL_AUTH_INSTAGRAM_SECRET")


# ---------------------------------------------------------------------------
# 12. build_user_response -- optional fields
# ---------------------------------------------------------------------------

def test_build_user_response_flow_and_platform_are_optional():
    from kirak.auth.utils.social import build_user_response

    response = build_user_response(
        {"id": 1, "email": "a@example.com"},
        "refresh-token",
        "access-token",
        expires_in=3600,
    )

    assert "flow" not in response["data"]
    assert "platform" not in response["data"]

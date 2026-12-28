# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Tests for the social provider catalog and extensibility layer:
  - Catalog completeness
  - Auth startup loading from manifest (valid, unknown name, missing package)
  - register_social_provider() (idempotent, conflict)
  - _redirect_uri_for() convention
"""
import pytest
from unittest.mock import MagicMock


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _set_test_env(monkeypatch):
    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "test-secret-at-least-32-bytes-!!")
    monkeypatch.delenv("KIRAK_AUTH_VERIFICATION_KEY", raising=False)


@pytest.fixture
def auth_no_providers(monkeypatch):
    """Auth instance with no social providers declared (empty _enabled_providers)."""
    _set_test_env(monkeypatch)
    from kirak.auth.auth import Auth
    return Auth(kirak=None)


@pytest.fixture
def make_auth(monkeypatch):
    """Factory: Auth instance whose manifest declares the given provider names, each with the
    credentials an enabled provider needs (a client id in auth.social, the secret in the environment)."""
    _set_test_env(monkeypatch)

    def _factory(providers):
        social = {}
        for provider in providers:
            name = provider.strip().lower()
            social[name] = {"client_id": "test-client"}
            monkeypatch.setenv(f"SOCIAL_AUTH_{name.upper().replace('-', '_')}_SECRET", "test-secret")
        manifest_auth = MagicMock(social_providers=providers, social=social)
        kirak = MagicMock()
        kirak.manifest.auth = manifest_auth
        from kirak.auth.auth import Auth
        return Auth(kirak=kirak)

    return _factory


@pytest.fixture
def make_configured_auth(monkeypatch):
    """Factory: Auth instance whose manifest declares the providers and their auth.social blocks;
    `env` holds the secrets set in the environment (none by default)."""
    _set_test_env(monkeypatch)

    def _factory(providers, social=None, env=None):
        for provider in providers:
            monkeypatch.delenv(f"SOCIAL_AUTH_{provider.upper().replace('-', '_')}_SECRET", raising=False)
        for name, value in (env or {}).items():
            monkeypatch.setenv(name, value)
        manifest_auth = MagicMock(social_providers=providers, social=social or {})
        kirak = MagicMock()
        kirak.manifest.auth = manifest_auth
        from kirak.auth.auth import Auth
        return Auth(kirak=kirak)

    return _factory


# ---------------------------------------------------------------------------
# 2. Startup loading from manifest
# ---------------------------------------------------------------------------

class TestSetupModuleLoading:
    def test_providers_in_manifest_are_loaded(self, make_auth):
        auth = make_auth(["github", "discord"])
        assert "github" in auth._enabled_providers
        assert "discord" in auth._enabled_providers

    def test_loaded_paths_match_discovery(self, make_auth):
        from kirak.auth.social.discovery import social_backends
        backends = social_backends()
        auth = make_auth(["github", "discord"])
        assert auth._enabled_providers["github"] == backends["github"].class_path
        assert auth._enabled_providers["discord"] == backends["discord"].class_path

    def test_empty_manifest_gives_empty_registry(self, make_auth):
        auth = make_auth([])
        assert auth._enabled_providers == {}

    def test_none_kirak_gives_empty_registry(self, auth_no_providers):
        assert auth_no_providers._enabled_providers == {}

    def test_unknown_name_raises_at_startup(self, make_auth):
        with pytest.raises(ValueError, match="Unknown social provider"):
            make_auth(["notareal-provider-xyz"])

    def test_unknown_name_error_includes_provider_name(self, make_auth):
        with pytest.raises(ValueError, match="notareal-provider-xyz"):
            make_auth(["notareal-provider-xyz"])

    def test_missing_package_raises_at_startup(self, monkeypatch, make_auth):
        from kirak.auth.social import discovery
        fake = discovery.SocialBackend(
            name="fake-provider", class_path="nonexistent.pkg.FakeClass", source="social-core",
            protocol="oauth2", settings_read=(),
            install_hint='pip install "social-auth-core[fake]"',
        )
        backends = {**discovery.social_backends(), "fake-provider": fake}
        monkeypatch.setattr(discovery, "social_backends", lambda: backends)
        with pytest.raises(ValueError, match=r"could not be imported.*social-auth-core\[fake\]"):
            make_auth(["fake-provider"])

    def test_kirak_backends_win_over_social_core(self, make_auth):
        auth = make_auth(["tiktok"])
        assert auth._enabled_providers["tiktok"] == "kirak.auth.social.backends.tiktok.TikTokOAuth2"

    def test_name_is_normalized_to_lowercase(self, make_auth):
        auth = make_auth(["GitHub"])
        assert "github" in auth._enabled_providers

    def test_mixed_case_catalog_key_resolves(self, make_auth):
        # "matWerk" is the only social-core backend whose cls.name is not lowercase.
        # Declared names are lowercased by _setup_module; the case-insensitive
        # fallback must still find the backend and store it under the lowercased key.
        auth = make_auth(["matWerk"])
        assert "matwerk" in auth._enabled_providers


class TestNoRedirectFlow:
    @pytest.mark.parametrize("name", ["telegram", "vk-openapi", "odnoklassniki-app", "twilio"])
    def test_a_provider_that_cannot_start_a_sign_in_stops_startup(self, make_auth, name):
        with pytest.raises(ValueError) as ei:
            make_auth([name])
        assert f"'{name}'" in str(ei.value)
        assert "cannot start a sign-in" in str(ei.value)

    def test_telegram_says_why_it_is_not_supported(self, make_auth):
        with pytest.raises(ValueError) as ei:
            make_auth(["telegram"])
        message = str(ei.value)
        assert "old login widget" in message
        assert "OpenID Connect" in message
        assert "not supported" in message

    def test_a_provider_with_a_redirect_flow_loads(self, make_auth):
        assert "github" in make_auth(["github"])._enabled_providers


class TestRequiredBackendSettings:
    def test_a_missing_url_stops_startup(self, make_configured_auth):
        env = {"SOCIAL_AUTH_GITHUB_ENTERPRISE_SECRET": "s"}
        with pytest.raises(ValueError, match=r"auth.social.github-enterprise\.url"):
            make_configured_auth(["github-enterprise"], social={"github-enterprise": {"client_id": "c"}}, env=env)

    def test_it_loads_once_the_url_is_set(self, make_configured_auth):
        env = {"SOCIAL_AUTH_GITHUB_ENTERPRISE_SECRET": "s"}
        social = {"github-enterprise": {"client_id": "c", "url": "https://ghe.example.com"}}
        assert "github-enterprise" in make_configured_auth(["github-enterprise"], social=social, env=env)._enabled_providers


class TestCredentialsAtStartup:
    """An enabled provider without the credentials it needs stops startup with a message that
    names what to set. Without this, /auth/<provider>/login redirected to the provider with
    client_id=None."""

    GITHUB_SECRET = {"SOCIAL_AUTH_GITHUB_SECRET": "s"}

    def test_missing_client_id_raises(self, make_configured_auth):
        with pytest.raises(ValueError, match=r"auth.social\.github\.client_id"):
            make_configured_auth(["github"], env=self.GITHUB_SECRET)

    def test_missing_secret_raises(self, make_configured_auth):
        with pytest.raises(ValueError, match="SOCIAL_AUTH_GITHUB_SECRET"):
            make_configured_auth(["github"], social={"github": {"client_id": "abc"}})

    def test_empty_values_count_as_missing(self, make_configured_auth):
        with pytest.raises(ValueError, match="client_id"):
            make_configured_auth(["github"], social={"github": {"client_id": ""}},
                                 env={"SOCIAL_AUTH_GITHUB_SECRET": ""})

    def test_the_message_names_both_when_both_are_missing(self, make_configured_auth):
        with pytest.raises(ValueError) as exc:
            make_configured_auth(["github"])
        assert "github" in str(exc.value)
        assert "auth.social.github.client_id" in str(exc.value)
        assert "SOCIAL_AUTH_GITHUB_SECRET" in str(exc.value)

    def test_a_provider_with_both_loads(self, make_configured_auth):
        auth = make_configured_auth(["github"], social={"github": {"client_id": "abc"}}, env=self.GITHUB_SECRET)
        assert "github" in auth._enabled_providers

    def test_the_block_name_may_use_an_underscore(self, make_configured_auth):
        auth = make_configured_auth(["google-oauth2"], social={"google_oauth2": {"client_id": "abc"}},
                                    env={"SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET": "s"})
        assert "google-oauth2" in auth._enabled_providers

    def test_kirak_own_backend_is_checked_too(self, make_configured_auth):
        with pytest.raises(ValueError, match="SOCIAL_AUTH_TIKTOK_SECRET"):
            make_configured_auth(["tiktok"], social={"tiktok": {"client_id": "key"}})

    def test_apple_also_needs_key_id_and_team_id(self, make_configured_auth):
        with pytest.raises(ValueError) as exc:
            make_configured_auth(["apple-id"], social={"apple-id": {"client_id": "com.example.service"}},
                                 env={"SOCIAL_AUTH_APPLE_ID_SECRET": "pem"})
        assert "key_id" in str(exc.value) and "team_id" in str(exc.value)

    def test_apple_with_every_setting_loads(self, make_configured_auth):
        social = {"apple-id": {"client_id": "com.example.service", "key_id": "K1", "team_id": "T1"}}
        auth = make_configured_auth(["apple-id"], social=social, env={"SOCIAL_AUTH_APPLE_ID_SECRET": "pem"})
        assert "apple-id" in auth._enabled_providers

    def test_a_provider_that_takes_no_client_credentials_loads_without_them(self, make_configured_auth):
        from kirak.auth.social.discovery import find_backend
        assert find_backend("steam").protocol in ("openid", "other")  # not an OAuth 2 / OIDC / OAuth 1 backend
        auth = make_configured_auth(["steam"])
        assert "steam" in auth._enabled_providers


# ---------------------------------------------------------------------------
# 3. register_social_provider()
# ---------------------------------------------------------------------------

class TestRegisterSocialProvider:
    def test_register_adds_to_enabled_providers(self, auth_no_providers):
        auth_no_providers.register_social_provider("custom-sso", "myapp.auth.CustomSSO")
        assert auth_no_providers._enabled_providers["custom-sso"] == "myapp.auth.CustomSSO"

    def test_register_idempotent(self, auth_no_providers):
        auth_no_providers.register_social_provider("custom-sso", "myapp.auth.CustomSSO")
        auth_no_providers.register_social_provider("custom-sso", "myapp.auth.CustomSSO")
        assert auth_no_providers._enabled_providers["custom-sso"] == "myapp.auth.CustomSSO"

    def test_register_conflict_raises(self, auth_no_providers):
        auth_no_providers.register_social_provider("custom-sso", "myapp.auth.CustomSSO")
        with pytest.raises(ValueError, match="already enabled"):
            auth_no_providers.register_social_provider("custom-sso", "myapp.auth.DifferentSSO")

    def test_register_empty_name_raises(self, auth_no_providers):
        with pytest.raises(ValueError, match="must not be empty"):
            auth_no_providers.register_social_provider("", "myapp.auth.CustomSSO")

    def test_register_bad_path_raises(self, auth_no_providers):
        with pytest.raises(ValueError, match="dotted import path"):
            auth_no_providers.register_social_provider("custom-sso", "nodots")


# ---------------------------------------------------------------------------
# 4. _redirect_uri_for() convention
# ---------------------------------------------------------------------------

class TestRedirectUriConvention:
    @staticmethod
    def _manifest(base_url="", **social):
        from kirak.core.manifest import KirakManifest

        m = KirakManifest(base_url=base_url)
        m.auth.social = dict(social)
        return m

    def test_configured_redirect_uri_returned(self):
        from kirak.auth.operations.social_login import _redirect_uri_for
        m = self._manifest(github={"redirect_uri": "https://api.example.com/auth/github/callback"})
        assert _redirect_uri_for("github", m, "/auth") == "https://api.example.com/auth/github/callback"

    def test_hyphenated_provider_matches_underscore_key(self):
        from kirak.auth.operations.social_login import _redirect_uri_for
        m = self._manifest(**{"linkedin-oauth2": {"redirect_uri": "https://x.io/cb"}})
        assert _redirect_uri_for("linkedin-oauth2", m, "/auth") == "https://x.io/cb"

    def test_configured_value_beats_base_url(self):
        from kirak.auth.operations.social_login import _redirect_uri_for
        m = self._manifest("https://api.example.com", **{"google-oauth2": {"redirect_uri": "https://other.example.com/cb"}})
        assert _redirect_uri_for("google-oauth2", m, "/auth") == "https://other.example.com/cb"

    def test_environment_is_not_consulted(self, monkeypatch):
        from kirak.auth.operations.social_login import _redirect_uri_for
        monkeypatch.setenv("KIRAK_AUTH_GITHUB_REDIRECT_URI", "https://env.example.com/cb")
        monkeypatch.setenv("KIRAK_BASE_URL", "https://env.example.com")
        assert _redirect_uri_for("github", self._manifest(), "/auth") == ""

    def test_base_url_fallback(self):
        from kirak.auth.operations.social_login import _redirect_uri_for
        assert _redirect_uri_for("discord", self._manifest("https://api.example.com"), "/auth") == "https://api.example.com/auth/discord/callback"

    def test_base_url_fallback_with_hyphenated_name(self):
        from kirak.auth.operations.social_login import _redirect_uri_for
        assert _redirect_uri_for("google-oauth2", self._manifest("https://api.example.com"), "/auth") == "https://api.example.com/auth/google-oauth2/callback"

    def test_base_url_fallback_uses_mount_path(self):
        from kirak.auth.operations.social_login import _redirect_uri_for
        m = self._manifest("https://api.example.com")
        assert _redirect_uri_for("github", m, "/api/auth") == "https://api.example.com/api/auth/github/callback"

    def test_empty_string_when_nothing_set(self):
        from kirak.auth.operations.social_login import _redirect_uri_for
        assert _redirect_uri_for("spotify", self._manifest(), "/auth") == ""

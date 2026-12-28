# SPDX-License-Identifier: Apache-2.0
"""The social login backends are read from the installed packages (kirak/auth/social/discovery.py).

Parsing the backend files instead of importing them must give the same answer as importing
them: if a social-core upgrade changes how backends are declared, these tests fail instead
of the list silently going wrong.
"""
import importlib
import inspect
import pkgutil

import pytest

from kirak.auth.social import discovery


def _imported_backends(package):
    """name -> class path of every backend in `package`, by importing each module."""
    from social_core.backends.base import BaseAuth

    module = importlib.import_module(package)
    found, failed = {}, set()
    for _, modname, _ in pkgutil.walk_packages(module.__path__, prefix=package + "."):
        try:
            mod = importlib.import_module(modname)
        except ImportError:
            failed.add(modname)
            continue
        for cls_name, cls in inspect.getmembers(mod, inspect.isclass):
            if issubclass(cls, BaseAuth) and cls.__module__ == modname and getattr(cls, "name", ""):
                found[cls.name] = f"{modname}.{cls_name}"
    return found, failed


class TestDiscoveryMatchesImport:
    def test_social_core_backends(self):
        imported, failed = _imported_backends(discovery.SOCIAL_CORE_PACKAGE)
        backends = discovery.social_backends()
        parsed = {n: b.class_path for n, b in backends.items() if b.source == "social-core"}
        overridden = {n for n, b in backends.items() if b.source == "kirak"}
        from_failed_modules = {n for n, path in parsed.items() if path.rsplit(".", 1)[0] in failed}
        assert {n: p for n, p in parsed.items() if n not in from_failed_modules} == {
            n: p for n, p in imported.items() if n not in overridden
        }

    def test_duplicate_names_keep_the_previously_generated_choice(self):
        backends = discovery.social_backends()
        assert backends["twitch"].class_path == "social_core.backends.twitch.TwitchOpenIdConnect"
        assert backends["helmholtz"].class_path == "social_core.backends.nfdi.NFDIOpenIdConnect"
        assert backends["fitbit"].class_path == "social_core.backends.fitbit.FitbitOAuth2"

    def test_backends_that_do_not_import_report_their_missing_packages(self):
        _, failed = _imported_backends(discovery.SOCIAL_CORE_PACKAGE)
        for backend in discovery.social_backends().values():
            if backend.class_path.rsplit(".", 1)[0] in failed:
                assert backend.missing_packages and backend.install_hint, backend.name

    def test_kirak_backends(self):
        imported, _ = _imported_backends(discovery.KIRAK_PACKAGE)
        parsed = {n: b.class_path for n, b in discovery.social_backends().items() if b.source == "kirak"}
        assert parsed == imported == {
            "bitbucket-oauth2": "kirak.auth.social.backends.bitbucket.KirakBitbucketOAuth2",
            "instagram": "kirak.auth.social.backends.instagram.KirakInstagramOAuth2",
            "tiktok": "kirak.auth.social.backends.tiktok.TikTokOAuth2",
        }


class TestBackendFacts:
    def test_protocols(self):
        backends = discovery.social_backends()
        assert backends["google-oauth2"].protocol == "oauth2"
        assert backends["twitter"].protocol == "oauth1"
        assert backends["okta-openidconnect"].protocol == "openid_connect"
        assert backends["saml"].protocol == "saml"

    @pytest.mark.parametrize("name,pkce", [
        ("github", False), ("discord", False), ("google-oauth2", False), ("tiktok", False),
        ("bitbucket-oauth2", False), ("twitter", False),
        ("twitter-oauth2", True), ("okta-openidconnect", True), ("auth0_openidconnect", True), ("oidc", True),
    ])
    def test_which_backends_do_pkce(self, name, pkce):
        """The backends whose code exchange sends a PKCE code_verifier (social-core's BaseOAuth2PKCE)."""
        assert discovery.social_backends()[name].pkce is pkce

    @pytest.mark.parametrize("name", ["telegram", "vk-openapi", "odnoklassniki-app", "twilio"])
    def test_backends_that_cannot_start_a_redirect_sign_in(self, name):
        assert discovery.social_backends()[name].redirect_flow is False

    @pytest.mark.parametrize("name", ["github", "google-oauth2", "okta-openidconnect", "twitter", "fedora", "saml",
                                      "tiktok", "instagram", "email", "discourse"])
    def test_backends_that_can(self, name):
        assert discovery.social_backends()[name].redirect_flow is True

    def test_the_flag_agrees_with_the_real_classes(self):
        """A backend has a redirect flow when its class defines auth_url (social-core's BaseAuth raises
        "Implement in subclass"); twilio is the one that defines it and still cannot sign anyone in."""
        from social_core.backends.base import BaseAuth
        from kirak.auth.operations.social_login import _load_backend_class
        for name, backend in discovery.social_backends().items():
            try:
                cls = _load_backend_class(backend.class_path)
            except ImportError:
                continue  # a package this environment lacks; the flag is still derived from the source
            defines = cls.auth_url is not BaseAuth.auth_url
            if name == "twilio":
                assert defines and backend.redirect_flow is False
            else:
                assert backend.redirect_flow is defines, name

    def test_settings_read_and_defaults(self):
        backends = discovery.social_backends()
        assert backends["auth0"].settings_read == ("DOMAIN",)
        assert "USE_UNIQUE_USER_ID" in backends["google-oauth2"].settings_with_default
        assert "KEY" not in backends["github"].settings_read

    def test_case_insensitive_lookup(self):
        assert discovery.find_backend("matwerk").name == "matWerk"
        assert discovery.find_backend("no-such-provider") is None

    @pytest.mark.parametrize("name,extra", [("saml", "saml"), ("shopify", "shopify"), ("google-onetap", "google-onetap")])
    def test_backends_needing_social_core_extras(self, name, extra, monkeypatch):
        monkeypatch.setattr(discovery, "_installed", lambda distribution: False)
        discovery.social_backends.cache_clear()
        try:
            backend = discovery.social_backends()[name]
            assert backend.missing_packages
            assert backend.install_hint == f'pip install "social-auth-core[{extra}]"'
        finally:
            discovery.social_backends.cache_clear()

    @pytest.mark.parametrize("installed", [True, False])
    def test_the_extra_does_not_depend_on_what_is_installed(self, installed, monkeypatch):
        """The generated social-providers.md names the extra a backend needs; it used the
        install hint, which exists only where the packages are missing, so the page changed with
        the environment that generated it."""
        monkeypatch.setattr(discovery, "_installed", lambda distribution: installed)
        discovery.social_backends.cache_clear()
        try:
            backend = discovery.social_backends()["google-onetap"]
            assert backend.requires_install == 'pip install "social-auth-core[google-onetap]"'
            assert bool(backend.install_hint) is not installed
            assert discovery.social_backends()["github"].requires_install is None
        finally:
            discovery.social_backends.cache_clear()


class TestStartup:
    def test_enabling_a_backend_with_missing_packages_fails_with_the_install_command(self, monkeypatch):
        from types import SimpleNamespace

        from cryptography.fernet import Fernet

        from kirak.auth import Auth
        monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", Fernet.generate_key().decode())
        onetap = discovery.social_backends()["google-onetap"]
        fake = discovery.SocialBackend(
            name=onetap.name, class_path=onetap.class_path, source=onetap.source, protocol=onetap.protocol,
            settings_read=onetap.settings_read, missing_packages=("google-auth",),
            install_hint='pip install "social-auth-core[google-onetap]"',
        )
        monkeypatch.setattr(discovery, "find_backend", lambda name: fake)
        kirak = SimpleNamespace(manifest=SimpleNamespace(auth=SimpleNamespace(social_providers=["google-onetap"])))
        with pytest.raises(ValueError, match=r"needs google-auth.*social-auth-core\[google-onetap\]"):
            Auth(kirak=kirak)


def test_display_names_are_backends_of_the_installed_social_core():
    from kirak.catalog.specs.auth import SOCIAL_DISPLAY_NAMES
    missing = sorted(set(SOCIAL_DISPLAY_NAMES) - set(discovery.social_backends()))
    assert missing == [], f"no longer backends of the installed social-core: {missing}"


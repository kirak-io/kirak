# SPDX-License-Identifier: Apache-2.0
"""Settings come from kirak.json.

Only secrets stay in the environment (DB_PASSWORD, provider and OAuth secrets, JWT keys).
"""

import json

import pytest

from kirak.core.manifest import KirakManifest, load_manifest


def _load(tmp_path, data=None):
    (tmp_path / "kirak.json").write_text(json.dumps({"version": "1", **(data or {})}), encoding="utf-8")
    return load_manifest(tmp_path)


class TestNewSections:
    def test_defaults(self, tmp_path):
        m = _load(tmp_path)
        assert (m.project_name, m.base_url, m.bulk_chunk_size) == ("", "", 500)
        assert m.database.type == "mysql" and m.database.host == "localhost" and m.database.port is None
        assert m.database.user == "root" and m.database.name == ""
        assert (m.database.pool_min, m.database.pool_max, m.database.pool_recycle_seconds) == (1, 10, 3600)
        assert m.branding.login_url == "" and m.branding.logo == ""
        assert m.auth.social == {} and m.auth.forgot_password_page_url == "" and m.auth.redirect_urls == []

    def test_values_are_read(self, tmp_path):
        m = _load(tmp_path, {
            "project_name": "Acme",
            "base_url": "https://api.acme.io/",
            "bulk_chunk_size": 100,
            "database": {"type": "postgres", "host": "db", "port": 5433, "name": "acme", "user": "app",
                         "pool_min": 2, "pool_max": 20, "pool_recycle_seconds": 60},
            "branding": {"logo": "https://acme.io/l.png", "support_email": "help@acme.io", "login_url": "/signin"},
            "auth": {"social": {"google-oauth2": {"client_id": "g-id"}, "apple-id": {"key_id": "K", "team_id": "T"}},
                     "forgot_password_page_url": "https://acme.io/forgot",
                     "redirect_urls": ["https://acme.io/auth"]},
        })
        assert m.base_url == "https://api.acme.io"  # trailing slash dropped
        assert m.database.port == 5433 and m.database.name == "acme"
        assert m.branding.login_url == "/signin" and m.branding.support_email == "help@acme.io"
        assert m.auth.social["google-oauth2"]["client_id"] == "g-id"
        assert m.auth.forgot_password_page_url == "https://acme.io/forgot"
        assert m.auth.redirect_urls == ["https://acme.io/auth"]

    @pytest.mark.parametrize("data", [
        {"database": {"password": "x"}},                     # secrets are not accepted in kirak.json
        {"database": {"type": "oracle"}},
        {"database": {"pool_max": 0}},
        {"branding": {"unknown": "x"}},
        {"bulk_chunk_size": 0},
        {"auth": {"social": {"Bad Name": {"client_id": "x"}}}},
        {"auth": {"social": {"google": {"client_secret": "x"}}}},  # secrets are not accepted
        {"auth": {"social": {"google": {"client_key": "x"}}}},     # tiktok's field, not google's
        {"auth": {"social": {"discord": {"team_id": "x"}}}},       # generic providers: id and redirect only
    ])
    def test_invalid_values_are_rejected(self, tmp_path, data):
        with pytest.raises(ValueError):
            _load(tmp_path, data)


class TestUnknownTopLevelKeys:
    def test_unknown_key_fails(self, tmp_path):
        with pytest.raises(ValueError, match="'debug' was unexpected"):
            _load(tmp_path, {"debug": True})

    def test_unknown_key_in_the_local_override_fails_too(self, tmp_path):
        (tmp_path / "kirak.json").write_text('{"version": "1"}', encoding="utf-8")
        (tmp_path / "kirak.local.json").write_text('{"debug": true}', encoding="utf-8")
        with pytest.raises(ValueError, match="'debug' was unexpected"):
            load_manifest(tmp_path)


class TestLocalOverride:
    def _write(self, tmp_path, base, override=None):
        (tmp_path / "kirak.json").write_text(json.dumps({"version": "1", **base}), encoding="utf-8")
        if override is not None:
            (tmp_path / "kirak.local.json").write_text(json.dumps(override), encoding="utf-8")
        return load_manifest(tmp_path)

    def test_objects_merge_and_other_values_are_replaced(self, tmp_path):
        m = self._write(
            tmp_path,
            {"base_url": "http://localhost:8000", "database": {"name": "app", "host": "localhost", "user": "root"},
             "cors": {"origins": ["http://a"], "allow_credentials": True}},
            {"base_url": "https://api.acme.io", "database": {"host": "db"}, "cors": {"origins": ["https://b"]}},
        )
        assert m.base_url == "https://api.acme.io"
        assert (m.database.host, m.database.name, m.database.user) == ("db", "app", "root")
        assert m.cors.origins == ["https://b"] and m.cors.allow_credentials is True

    def test_missing_override_changes_nothing(self, tmp_path):
        assert self._write(tmp_path, {"base_url": "http://x"}).base_url == "http://x"

    def test_override_is_validated_like_kirak_json(self, tmp_path):
        with pytest.raises(ValueError, match="validation failed"):
            self._write(tmp_path, {}, {"database": {"password": "nope"}})

    def test_invalid_override_json_names_the_file(self, tmp_path):
        (tmp_path / "kirak.json").write_text('{"version": "1"}', encoding="utf-8")
        (tmp_path / "kirak.local.json").write_text("{not json", encoding="utf-8")
        with pytest.raises(ValueError, match="kirak.local.json"):
            load_manifest(tmp_path)

    def test_override_alone_is_not_enough(self, tmp_path):
        (tmp_path / "kirak.local.json").write_text('{"version": "1"}', encoding="utf-8")
        with pytest.raises(FileNotFoundError):
            load_manifest(tmp_path)


class TestDatabaseConfig:
    def _cfg(self, tmp_path, monkeypatch, db=None, env=None):
        from kirak.core.database.factory import get_database_config

        for name in ("DB_TYPE", "DB_HOST", "DB_PORT", "DB_NAME", "DB_USER", "DB_PASSWORD"):
            monkeypatch.delenv(name, raising=False)
        for k, v in (env or {}).items():
            monkeypatch.setenv(k, v)
        return get_database_config(_load(tmp_path, {"database": db or {"name": "app"}}).database)

    def test_settings_come_from_manifest_and_password_from_env(self, tmp_path, monkeypatch):
        cfg = self._cfg(tmp_path, monkeypatch, {"name": "app", "host": "db.internal", "user": "u"}, {"DB_PASSWORD": "pw"})
        assert (cfg["host"], cfg["user"], cfg["database"], cfg["password"]) == ("db.internal", "u", "app", "pw")

    def test_env_settings_are_ignored(self, tmp_path, monkeypatch):
        cfg = self._cfg(tmp_path, monkeypatch, env={"DB_HOST": "env-host", "DB_NAME": "env-db", "DB_USER": "env-user"})
        assert (cfg["host"], cfg["database"], cfg["user"]) == ("localhost", "app", "root")

    def test_default_port_follows_type(self, tmp_path, monkeypatch):
        assert self._cfg(tmp_path, monkeypatch, {"name": "a", "type": "postgres"})["port"] == 5432
        assert self._cfg(tmp_path, monkeypatch, {"name": "a", "type": "mysql"})["port"] == 3306
        assert self._cfg(tmp_path, monkeypatch, {"name": "a", "port": 4000})["port"] == 4000

    def test_missing_name_names_the_manifest_key(self, tmp_path, monkeypatch):
        from kirak.core.exceptions import ConfigurationError

        with pytest.raises(ConfigurationError, match="database.name"):
            self._cfg(tmp_path, monkeypatch, {"host": "h"})

    def test_pool_bounds(self, tmp_path, monkeypatch):
        with pytest.raises(ValueError, match="must not exceed"):
            self._cfg(tmp_path, monkeypatch, {"name": "a", "pool_min": 5, "pool_max": 2})

    def test_loads_kirak_json_from_cwd_when_not_given(self, tmp_path, monkeypatch):
        from kirak.core.database.factory import get_database_config

        _load(tmp_path, {"database": {"name": "from-cwd"}})
        monkeypatch.chdir(tmp_path)
        assert get_database_config()["database"] == "from-cwd"


class TestSocialSettings:
    def _strategy(self, **social):
        from kirak.auth.social.storage import KirakStorage
        from kirak.auth.social.strategy import FastAPIStrategy

        class _K:
            manifest = KirakManifest(base_url="https://api.acme.io")

        _K.manifest.auth.social = dict(social)
        return FastAPIStrategy(storage_class=KirakStorage, kirak=_K())

    def test_backend_settings_from_the_provider_block(self):
        """Settings beyond client_id/redirect_uri reach social-core, e.g. auth0's DOMAIN."""
        from social_core.backends.auth0 import Auth0OAuth2
        strat = self._strategy(auth0={"client_id": "a-id", "domain": "acme.eu.auth0.com"})
        assert strat.get_setting("SOCIAL_AUTH_AUTH0_DOMAIN") == "acme.eu.auth0.com"
        assert Auth0OAuth2(strat).setting("DOMAIN") == "acme.eu.auth0.com"

    def test_non_string_values_pass_through(self):
        org = {"en-US": {"name": "acme", "displayname": "Acme", "url": "https://acme.io"}}
        strat = self._strategy(saml={"org_info": org}, **{"apple-id": {"email_as_username": False}})
        assert strat.get_setting("SOCIAL_AUTH_SAML_ORG_INFO") == org
        assert strat.get_setting("SOCIAL_AUTH_APPLE_ID_EMAIL_AS_USERNAME") is False

    def test_longest_block_name_wins(self):
        strat = self._strategy(**{"github": {"client_id": "g"}, "github-enterprise-org": {"name": "acme"}})
        assert strat.get_setting("SOCIAL_AUTH_GITHUB_ENTERPRISE_ORG_NAME") == "acme"
        with pytest.raises(KeyError):
            self._strategy(github={"client_id": "g"}).get_setting("SOCIAL_AUTH_GITHUB_ENTERPRISE_ORG_NAME")

    def test_secret_backend_settings_from_env(self, monkeypatch):
        monkeypatch.setenv("SOCIAL_AUTH_AZUREAD_B2C_OAUTH2_CLIENT_ASSERTION", "assertion-value")
        strat = self._strategy(**{"azuread-b2c-oauth2": {"client_id": "az"}})
        assert strat.get_setting("SOCIAL_AUTH_AZUREAD_B2C_OAUTH2_CLIENT_ASSERTION") == "assertion-value"

    def test_non_secret_backend_settings_are_not_read_from_env(self, monkeypatch):
        monkeypatch.setenv("SOCIAL_AUTH_AUTH0_DOMAIN", "env.auth0.com")
        with pytest.raises(KeyError):
            self._strategy(auth0={"client_id": "a"}).get_setting("SOCIAL_AUTH_AUTH0_DOMAIN")

    def test_client_id_from_manifest_secret_from_env(self, monkeypatch):
        monkeypatch.setenv("SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET", "s3cret")
        strat = self._strategy(**{"google-oauth2": {"client_id": "g-id"}})
        assert strat.get_setting("SOCIAL_AUTH_GOOGLE_OAUTH2_KEY") == "g-id"
        assert strat.get_setting("SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET") == "s3cret"

    def test_client_id_env_is_not_read(self, monkeypatch):
        monkeypatch.setenv("KIRAK_AUTH_GOOGLE_CLIENT_ID", "env-id")
        with pytest.raises(KeyError):
            self._strategy().get_setting("SOCIAL_AUTH_GOOGLE_OAUTH2_KEY")

    def test_direct_social_auth_key_env_is_not_read(self, monkeypatch):
        monkeypatch.setenv("SOCIAL_AUTH_GOOGLE_OAUTH2_KEY", "direct")
        with pytest.raises(KeyError):
            self._strategy().get_setting("SOCIAL_AUTH_GOOGLE_OAUTH2_KEY")

    def test_other_provider_client_id_from_manifest_secret_from_env(self, monkeypatch):
        monkeypatch.setenv("SOCIAL_AUTH_LINKEDIN_OAUTH2_SECRET", "li-secret")
        strat = self._strategy(**{"linkedin-oauth2": {"client_id": "li-id", "redirect_uri": "https://a.io/cb"}})
        assert strat.get_setting("SOCIAL_AUTH_LINKEDIN_OAUTH2_KEY") == "li-id"
        assert strat.get_setting("SOCIAL_AUTH_LINKEDIN_OAUTH2_REDIRECT_URI") == "https://a.io/cb"
        assert strat.get_setting("SOCIAL_AUTH_LINKEDIN_OAUTH2_SECRET") == "li-secret"

    def test_other_provider_key_env_is_not_read(self, monkeypatch):
        monkeypatch.setenv("SOCIAL_AUTH_DISCORD_KEY", "env-id")
        with pytest.raises(KeyError):
            self._strategy().get_setting("SOCIAL_AUTH_DISCORD_KEY")

    def test_request_host_and_scheme_derive_from_base_url(self):
        strat = self._strategy()
        assert strat.request_host() == "api.acme.io"
        assert strat.request_is_secure() is True
        assert strat.build_absolute_uri("/x") == "https://api.acme.io/x"

    def test_without_kirak_falls_back_to_localhost(self):
        from kirak.auth.social.storage import KirakStorage
        from kirak.auth.social.strategy import FastAPIStrategy

        strat = FastAPIStrategy(storage_class=KirakStorage)
        assert strat.request_host() == "localhost" and strat.request_is_secure() is False


class TestNoEnvironmentReadsForConfiguration:
    def test_package_only_reads_secrets(self):
        """Every environment read in the package is a secret or a connection string, or one of the
        `kirak` command's own variables (CLI_ENV_VARS), which configure the tool, not an app."""
        import re
        from pathlib import Path

        import kirak
        from kirak.catalog.specs.core import AWS_ENV_VARS, CLI_ENV_VARS

        cli_names = {spec.name for spec in CLI_ENV_VARS}
        aws_names = {spec.name for spec in AWS_ENV_VARS}

        allowed = re.compile(
            r"(SECRET|PRIVATE_KEY|PASSWORD|TOKEN|API_KEY|VERIFICATION_KEY|ACCESS_KEY|"
            r"KIRAK_REDIS_URL|CREDENTIALS|_DSN|AUTH_TOKEN)"
        )
        offenders = []
        for py in Path(kirak.__file__).parent.rglob("*.py"):
            text = py.read_text(encoding="utf-8-sig")
            for m in re.finditer(r"(?:getenv|environ\.get)\(\s*[\"']([A-Z0-9_]+)[\"']", text):
                name = m.group(1)
                # AWS's own variables (AWS_ENV_VARS), read only by the AWS client.
                if py.name == "aws_credentials.py" and name in aws_names:
                    continue
                if not allowed.search(name) and name not in cli_names:
                    offenders.append(f"{py.name}: {name}")
        assert offenders == [], offenders

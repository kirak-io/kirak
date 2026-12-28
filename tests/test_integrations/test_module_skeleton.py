# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The module validates, is registered only when enabled, reads its
instances from kirak.json, refuses to start without the keyring, and creates the connection model."""
import json
from pathlib import Path

import pytest

from kirak.catalog import specs
from kirak.core.exceptions import ConfigurationError
from kirak.core.manifest import IntegrationsManifest
from kirak.core.providers import ProviderSet
from kirak.integrations import IntegrationsModule
from kirak.integrations.providers.api_key import ApiKeyIntegration
from kirak.integrations.providers.oauth2 import OAuth2Integration
from kirak.integrations.providers.registry import create_integrations_registry
from kirak.validation import validate_project
from tests.test_cli.leak_harness import run_cli
from tests.test_validation.test_validate import ALL_EXTRAS, _codes, _project

KEYRING = "KIRAK_AUTH_ENCRYPTION_KEYS"
MODELS_FILE = Path(__file__).parents[2] / "kirak" / "integrations" / "integrations_models.json"

GOOD_OAUTH = {"type": "oauth2", "base_url": "https://api.github.com", "client_id": "Iv1.abc"}
GOOD_KEY = {"type": "api_key", "base_url": "https://api.weather.example", "key_owner": "app"}


@pytest.fixture
def keyring(monkeypatch):
    monkeypatch.setenv(KEYRING, "MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTIzNDU2Nzg5MDE=")


def _validate(root):
    return validate_project(root, available_extras=set(ALL_EXTRAS) | {"integrations"})


def _integrations(tmp_path, providers):
    return _project(tmp_path, manifest={
        "modules": ["integrations"],
        "integrations": {"providers": providers},
    })


class TestValidation:
    def test_good_instances_pass(self, tmp_path, keyring):
        problems = _validate(_integrations(tmp_path, {"github": GOOD_OAUTH, "weather": GOOD_KEY}))
        assert _codes(problems, "error") == []

    def test_there_is_no_default_provider(self, tmp_path, keyring):
        """Every call names its integration, so kirak.json has no default_provider."""
        root = _project(tmp_path, manifest={
            "modules": ["integrations"],
            "integrations": {"default_provider": "github", "providers": {"github": GOOD_OAUTH}},
        })
        problems = _validate(root)
        assert "default_provider_missing" not in _codes(problems)
        assert [p.path for p in problems if p.code == "schema_additional_properties"] == ["integrations"]

    def test_a_call_without_a_name_is_refused(self):
        from kirak.core.exceptions import KirakException

        providers = ProviderSet(create_integrations_registry(), None, {"github": GOOD_OAUTH}, required=False,
                                has_default=False)
        providers.validate()
        with pytest.raises(KirakException) as exc:
            providers.get()
        assert "Name the integrations instance" in exc.value.message

    def test_missing_keyring_is_an_error(self, tmp_path, monkeypatch):
        monkeypatch.delenv(KEYRING, raising=False)
        problems = _validate(_integrations(tmp_path, {"github": GOOD_OAUTH}))
        assert "integration_keyring_missing" in _codes(problems, "error")

    def test_keyring_in_env_names_is_enough(self, tmp_path, monkeypatch):
        """The names the runtime will have decide, not this process's environment."""
        monkeypatch.delenv(KEYRING, raising=False)
        root = _integrations(tmp_path, {"github": GOOD_OAUTH})
        problems = validate_project(root, available_extras=set(ALL_EXTRAS) | {"integrations"}, env_names=[KEYRING])
        assert "integration_keyring_missing" not in _codes(problems)

    def test_keyring_not_in_env_names_is_an_error(self, tmp_path, keyring):
        root = _integrations(tmp_path, {"github": GOOD_OAUTH})
        problems = validate_project(root, available_extras=set(ALL_EXTRAS) | {"integrations"}, env_names=[])
        assert "integration_keyring_missing" in _codes(problems, "error")

    def test_keyring_in_dot_env_passes_kirak_validate(self, tmp_path, monkeypatch):
        """A project set up as the docs say (keyring in .env) validates."""
        monkeypatch.delenv(KEYRING, raising=False)
        root = _integrations(tmp_path, {"github": GOOD_OAUTH})
        (root / ".env").write_text(f"{KEYRING}=MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTIzNDU2Nzg5MDE=\n", encoding="utf-8")
        monkeypatch.chdir(root)
        result = run_cli(["validate", "--json", "--extras", ",".join(ALL_EXTRAS + ["integrations"])])
        assert "integration_keyring_missing" not in [p["code"] for p in result.envelope["problems"]]

    def test_client_id_is_required(self, tmp_path, keyring):
        bad = {k: v for k, v in GOOD_OAUTH.items() if k != "client_id"}
        problems = _validate(_integrations(tmp_path, {"github": bad}))
        assert "provider_setting_missing" in _codes(problems, "error")

    @pytest.mark.parametrize("key, value", [
        ("base_url", "http://api.github.com"),
        ("token_url", "http://github.com/oauth/token"),
    ])
    def test_plain_http_urls_are_refused(self, tmp_path, keyring, key, value):
        bad = {**GOOD_OAUTH, key: value}
        problems = _validate(_integrations(tmp_path, {"github": bad}))
        assert "integration_url_not_https" in _codes(problems, "error")

    def test_api_key_with_scope_is_refused(self, tmp_path, keyring):
        bad = {**GOOD_KEY, "scope": ["read"]}
        problems = _validate(_integrations(tmp_path, {"weather": bad}))
        assert "integration_scope_on_api_key" in _codes(problems, "error")

    def test_key_owner_must_be_app_or_user(self, tmp_path, keyring):
        bad = {**GOOD_KEY, "key_owner": "team"}
        problems = _validate(_integrations(tmp_path, {"weather": bad}))
        assert "integration_key_owner_invalid" in _codes(problems, "error")

    def test_a_secret_in_kirak_json_is_refused(self, tmp_path, keyring):
        bad = {**GOOD_OAUTH, "client_secret": "s3cr3t"}
        problems = _validate(_integrations(tmp_path, {"github": bad}))
        assert "secret_in_manifest" in _codes(problems, "error")

    def test_unknown_type_is_a_warning(self, tmp_path, keyring):
        problems = _validate(_integrations(tmp_path, {"github": {"type": "saml", "base_url": "https://x.example"}}))
        assert "unknown_provider_type" in _codes(problems, "warning")

    def test_module_off_means_no_checks_run(self, tmp_path, monkeypatch):
        monkeypatch.delenv(KEYRING, raising=False)
        problems = _validate(_project(tmp_path, manifest={
            "integrations": {"providers": {"github": GOOD_OAUTH}},
        }))
        assert "integration_keyring_missing" not in _codes(problems)


class TestInstances:
    def test_each_type_is_built_as_its_class(self, monkeypatch):
        monkeypatch.setenv("KIRAK_INTEGRATION_GITHUB_CLIENT_SECRET", "shh")
        providers = ProviderSet(create_integrations_registry(), "github",
                                {"github": {"type": "oauth2", **{k: v for k, v in GOOD_OAUTH.items() if k != "type"}},
                                 "weather": GOOD_KEY},
                                env_prefix="KIRAK_INTEGRATION", required=False)
        github = providers.get("github")
        assert isinstance(github, OAuth2Integration)
        assert github.client_id == "Iv1.abc" and github.client_secret == "shh"
        assert github.base_url == "https://api.github.com"
        assert isinstance(providers.get("weather"), ApiKeyIntegration)

    def test_the_live_check_is_pending_until_the_endpoints_are_known(self):
        import asyncio
        from kirak.core.provider_check import CheckResult
        provider = OAuth2Integration({"name": "github", **GOOD_OAUTH})
        result = asyncio.run(provider._check_live(write=False, timeout=5))
        assert isinstance(result, CheckResult) and result.code == "INTEGRATION_CHECK_PENDING"


class TestStartup:
    def test_refuses_to_start_without_the_keyring(self, monkeypatch):
        monkeypatch.delenv(KEYRING, raising=False)
        module = IntegrationsModule.__new__(IntegrationsModule)
        with pytest.raises(ConfigurationError):
            module.validate_startup()

    def test_starts_with_the_keyring(self, keyring):
        module = IntegrationsModule.__new__(IntegrationsModule)
        module.validate_startup()

    def test_no_jwt_fallback(self, monkeypatch):
        monkeypatch.delenv(KEYRING, raising=False)
        monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "a-jwt-secret-that-is-long-enough-to-pass!!")
        module = IntegrationsModule.__new__(IntegrationsModule)
        with pytest.raises(ConfigurationError):
            module.validate_startup()


class TestModel:
    def test_connections_model_matches_the_design(self):
        model = json.loads(MODELS_FILE.read_text(encoding="utf-8"))["integration_connections"]
        schema = model["schema"]
        assert {"integration", "user_id", "account_id", "status", "scopes", "credentials", "connection_values",
                "key_id", "expires_at", "version", "refresh_lease_until", "last_error"} <= set(schema)
        assert schema["refresh_lease_until"]["required"] is True
        assert schema["status"]["enum"] == ["active", "needs_reauth", "revoked"]
        assert model["access"]["fields"]["credentials"] == {"read": [], "write": ["system"]}
        assert model["internal"] is True

    def test_the_unique_key_is_integration_user_account(self):
        model = json.loads(MODELS_FILE.read_text(encoding="utf-8"))["integration_connections"]
        assert {"columns": ["integration", "user_id", "account_id"], "unique": True} in model["indexes"]


class TestCatalogAndRegistration:
    def test_the_module_is_in_the_catalog(self):
        spec = specs.MODULES_BY_NAME["integrations"]
        assert spec.pip_extra == "integrations" and spec.manifest_section == "integrations"
        assert [p.type for p in spec.provider_kinds[0].providers] == ["oauth2", "api_key"]
        assert [op.name for op in spec.operations] == [
            "list_integrations", "list_connections", "start_connect", "open_connect", "finish_connect", "disconnect",
            "save_key", "handle_webhook", "set_site", "check_connection", "get", "post", "put", "patch", "delete",
        ]  # the connect flow (IN4), the client calls (IN5) and the user's keys (IN6)

    def test_the_manifest_has_the_section(self):
        assert IntegrationsManifest().providers == {}

    def test_registered_by_the_package(self):
        import kirak.integrations  # noqa: F401  (registers the module)
        from kirak.kirak_instance import Kirak
        assert "integrations" in Kirak._module_registry

# SPDX-License-Identifier: Apache-2.0
"""Tests for kirak.catalog and the `kirak modules` / `kirak providers` / `kirak catalog` commands."""
import json
import os
from types import SimpleNamespace

import pytest

import kirak.catalog as catalog
from kirak.catalog import assemble
from kirak.cli import output
from kirak.core.problems import UsageError
from tests.test_cli.leak_harness import (
    CANARY_PROCESS_TOKEN,
    assert_no_leak,
    run_cli,
    secret_project,
)


@pytest.fixture(autouse=True)
def restore_environ():
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = secret_project(tmp_path / "proj")
    monkeypatch.chdir(root)
    monkeypatch.setenv("GITHUB_TOKEN", CANARY_PROCESS_TOKEN)
    return root


class FakeProvider:
    """A third-party SMS provider."""
    SECRET_FIELDS = ("api_token",)


class SupportsFancyThing:
    pass


class FakeCapableProvider(FakeProvider, SupportsFancyThing):
    """Capable third-party provider."""


def _entry_point(name, target, loads=None, error=None):
    def load():
        if error:
            raise error
        return loads
    return SimpleNamespace(name=name, value=target, load=load)


class TestInstalledCatalog:
    def test_is_json_serializable_and_stamped(self):
        data = catalog.installed_catalog()
        json.dumps(data)
        assert data["catalog_format"] == assemble.CATALOG_FORMAT
        assert {m["name"] for m in data["modules"]} == {
            "auth", "ai", "integrations", "mcp", "monitoring", "notifications", "payments", "scheduler", "storage",
            "vector",
        }

    def test_core_facts_come_from_the_schema_and_specs(self):
        from kirak import schemas
        core = catalog.installed_catalog()["core"]
        field = schemas.load_schema("model")["definitions"]["field"]
        assert core["field_types"] == field["properties"]["type"]["enum"]
        assert "before_create" in core["crud_hook_events"]

    def test_social_and_ai_model_providers(self):
        data = catalog.installed_catalog()
        social = {p["name"]: p for p in data["social_providers"]}
        google = social["google-oauth2"]
        assert {k: google[k] for k in ("display_name", "protocol", "source", "class_path", "installed",
                                       "settings_block", "settings", "secret_env_var")} == {
            "display_name": "Google", "protocol": "oauth2", "source": "social-core",
            "class_path": "social_core.backends.google.GoogleOAuth2", "installed": True,
            "settings_block": "auth.social.google-oauth2", "settings": ["client_id", "redirect_uri", "scope", "allow_no_email", "require_verified_email", "audience", "nonce"],
            "secret_env_var": "SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET",
        }
        assert google["description"] == "Sign in with Google over OAuth 2.0."
        domain = next(e for e in social["auth0"]["extra_settings"] if e["name"] == "DOMAIN")
        assert (domain["kirak_key"], domain["env_var"]) == ("auth.social.auth0.domain", None)
        assert domain["required"] is True
        ghe_url = next(e for e in social["github-enterprise"]["extra_settings"] if e["name"] == "URL")
        assert (ghe_url["kirak_key"], ghe_url["required"]) == ("auth.social.github-enterprise.url", True)
        assert not any(e["required"] for e in social["github"]["extra_settings"])
        assertion = next(e for e in social["azuread-b2c-oauth2"]["extra_settings"] if e["name"] == "CLIENT_ASSERTION")
        assert (assertion["kirak_key"], assertion["env_var"]) == (
            None, "SOCIAL_AUTH_AZUREAD_B2C_OAUTH2_CLIENT_ASSERTION")
        unsettable = [(p["name"], e["name"]) for p in data["social_providers"] for e in p["extra_settings"]
                      if not e["kirak_key"] and not e["env_var"]]
        assert unsettable == []  # Every setting a backend reads can be set
        assert social["yammer"]["display_name"] == "Yammer"  # derived, not hand-written
        apple_client = next(e for e in social["apple-id"]["extra_settings"] if e["name"] == "CLIENT")
        assert apple_client["kirak_key"] == "auth.social.apple-id.client_id"
        assert social["apple-id"]["settings"] == ["client_id", "key_id", "team_id", "redirect_uri", "scope", "allow_no_email", "require_verified_email", "audience", "nonce"]
        assert social["github"]["settings"] == ["client_id", "redirect_uri", "scope", "allow_no_email", "require_verified_email", "require_public_email"]
        assert social["apple-id"]["secret_env_var"] == "SOCIAL_AUTH_APPLE_ID_SECRET"
        assert (social["github"]["pkce"], social["okta-openidconnect"]["pkce"]) == (False, True)
        assert (social["github"]["redirect_flow"], social["telegram"]["redirect_flow"]) == (True, False)
        assert social["discord"]["secret_env_var"] == "SOCIAL_AUTH_DISCORD_SECRET"
        # A backend that takes no client credentials (OpenID 2, SAML, password, ...) has no secret,
        # as startup and kirak validate say (auth/social/credentials.py).
        assert [social[name]["secret_env_var"] for name in ("ubuntu", "yandex-openid", "username")] == [None] * 3
        assert {p["name"] for p in data["ai_model_providers"]} == {"openai", "anthropic", "google", "bedrock_mantle"}


class TestInstalledOrNot:
    def test_extras_decide_installed(self):
        providers = catalog.providers("payments", available_extras=["payments-razorpay"])
        installed = {p["type"]: p["installed"] for p in providers}
        # The providers that call their gateway over httpx need no extra.
        no_extra = ("stripe", "stripe_connect", "paypal", "paddle", "paystack", "flutterwave",
                    "mercadopago", "xendit", "airwallex", "omise", "telr")
        assert installed == {
            "razorpay": True, "square": False,
            **{name: True for name in no_extra},
        }
        square = next(p for p in providers if p["type"] == "square")
        assert square["install_hint"] == 'pip install "kirak[payments-square]"'
        assert square["secrets"][0]["env_var"] == "KIRAK_PAYMENT_<INSTANCE>_ACCESS_TOKEN"

    def test_a_group_extra_covers_its_members(self):
        providers = catalog.providers("payments", available_extras=["all-payments"])
        assert all(p["installed"] for p in providers)

    def test_no_extras_means_nothing_optional_is_installed(self):
        modules = {m["name"]: m["installed"] for m in catalog.modules(available_extras=[])}
        assert modules["auth"] and modules["payments"]
        assert not modules["ai"] and not modules["storage"]

    def test_module_summary_includes_provider_counts(self):
        by_name = {m["name"]: m for m in catalog.modules(available_extras=[])}
        payments = by_name["payments"]
        assert "providers_installed" in payments
        assert "providers_total" in payments
        # httpx-only providers (paypal, paddle, etc.) are installed without any extra
        assert payments["providers_total"] > 0
        assert payments["providers_installed"] < payments["providers_total"]
        # auth has no provider kinds
        auth = by_name["auth"]
        assert auth["providers_total"] == 0
        assert auth["providers_installed"] == 0

    def test_all_providers_installed_with_group_extra(self):
        payments = next(m for m in catalog.modules(available_extras=["all-payments"]) if m["name"] == "payments")
        assert payments["providers_installed"] == payments["providers_total"]

    def test_without_extras_this_python_decides(self, monkeypatch):
        monkeypatch.setattr(assemble, "_importable", lambda name: name != "razorpay")
        installed = {p["type"]: p["installed"] for p in catalog.providers("payments")}
        assert installed["razorpay"] is False and installed["stripe"] is True


class TestThirdPartyProviders:
    def test_entry_point_provider_is_listed_with_its_secrets(self, monkeypatch):
        eps = {"kirak.notifications_sms_providers": [_entry_point("acme_sms", "acme.sms:Provider", FakeProvider)]}
        monkeypatch.setattr(assemble, "entry_points", lambda group: eps.get(group, []))
        providers = catalog.providers("notifications", kind="sms")
        acme = next(p for p in providers if p["type"] == "acme_sms")
        assert (acme["source"], acme["installed"], acme["summary"]) == ("entry_point", True, "A third-party SMS provider.")
        assert acme["secrets"][0]["env_var"] == "KIRAK_NOTIFICATION_SMS_<INSTANCE>_API_TOKEN"

    def test_capabilities_are_read_from_the_class(self, monkeypatch):
        eps = {"kirak.payments_providers": [_entry_point("acme_pay", "acme:Pay", FakeCapableProvider)]}
        monkeypatch.setattr(assemble, "entry_points", lambda group: eps.get(group, []))
        acme = catalog.provider("payments", "acme_pay")
        assert acme["capabilities"] == ["SupportsFancyThing"]

    def test_a_broken_package_is_reported_not_raised(self, monkeypatch):
        eps = {"kirak.storage_providers": [_entry_point("broken", "x:Y", error=ImportError("no module x"))]}
        monkeypatch.setattr(assemble, "entry_points", lambda group: eps.get(group, []))
        broken = catalog.provider("storage", "broken")
        assert broken["installed"] is False and "no module x" in broken["load_error"]


class TestModuleDetail:
    def test_hook_events_are_derived_from_operations(self):
        payments = catalog.module("payments")
        names = [e["name"] for e in payments["hook_events"]]
        assert "before_webhook" in names and "after_charge_off_session" in names
        assert payments["internal_models"]

    def test_extra_hook_events(self):
        scheduler = catalog.module("scheduler")
        assert [e["name"] for e in scheduler["hook_events"]] == [
            "before_enqueue", "after_enqueue", "before_job", "after_job", "on_job_failure",
        ]

    def test_settings_schema_is_self_contained(self):
        notifications = catalog.module("notifications")
        assert "$ref" not in json.dumps(notifications["settings_schema"])
        assert "default_provider" in notifications["settings_schema"]["properties"]["email"]["properties"]

    def test_unknown_names_are_usage_errors(self):
        with pytest.raises(UsageError) as exc:
            catalog.module("nope")
        assert exc.value.code == assemble.UNKNOWN_MODULE
        with pytest.raises(UsageError) as exc:
            catalog.providers("notifications", kind="fax")
        assert exc.value.code == assemble.UNKNOWN_PROVIDER_KIND
        with pytest.raises(UsageError) as exc:
            catalog.provider("payments", "nope")
        assert exc.value.code == assemble.UNKNOWN_PROVIDER

    def test_example_block_nests_by_manifest_path(self):
        ses = catalog.provider("notifications", "aws_ses")
        assert ses["example"] == {"notifications": {"email": {
            "default_provider": "aws_ses", "providers": {"aws_ses": {"type": "aws_ses", "aws_region": "<aws_region>"}},
        }}}


class TestProjectOverlay:
    def test_enabled_modules_and_configured_instances(self, project):
        data = catalog.project_catalog(project)
        payments = next(m for m in data["modules"] if m["name"] == "payments")
        assert payments["enabled"] is True
        configured = payments["provider_kinds"][0]["configured"]
        assert configured == {"default_provider": "main", "instances": [{"name": "main", "type": "stripe", "builtin": True}]}
        assert data["project"]["enabled_modules"] == ["auth", "payments"]

    def test_providers_show_where_they_are_configured(self, project):
        stripe = catalog.provider("payments", "stripe", root=project)
        assert stripe["configured_instances"] == ["main"]

    def test_project_lists_its_required_extras(self, project):
        data = catalog.project_catalog(project)
        assert data["project"]["required_extras"] == catalog.required_extras(project)


def _manifest_project(root, manifest, agents=None):
    root.mkdir()
    (root / "kirak.json").write_text(json.dumps(manifest), encoding="utf-8")
    for name, agent in (agents or {}).items():
        (root / "agents").mkdir(exist_ok=True)
        (root / "agents" / f"{name}.json").write_text(json.dumps(agent), encoding="utf-8")
    return root


class TestRequiredExtras:
    def test_database_driver(self, tmp_path):
        assert catalog.required_extras(_manifest_project(tmp_path / "m", {})) == ["mysql"]
        assert catalog.required_extras(_manifest_project(tmp_path / "p", {"database": {"type": "postgres"}})) == ["postgres"]
        assert catalog.required_extras(_manifest_project(tmp_path / "s", {"database": {"type": "sqlite"}})) == []

    def test_enabled_modules_and_their_providers(self, tmp_path):
        root = _manifest_project(tmp_path / "proj", {
            "database": {"type": "sqlite"},
            "modules": ["mcp", "integrations", "storage", "notifications"],
            "storage": {"providers": {"files": {"type": "gcs"}}},
            "notifications": {"sms": {"providers": {"sms": {"type": "twilio"}}}},
        })
        assert catalog.required_extras(root) == ["integrations", "mcp", "notifications-twilio", "storage", "storage-gcs"]

    def test_providers_of_a_module_that_is_not_enabled_are_left_out(self, tmp_path):
        root = _manifest_project(tmp_path / "proj", {
            "database": {"type": "sqlite"},
            "modules": [],
            "payments": {"providers": {"main": {"type": "stripe"}}},
            "notifications": {"sms": {"providers": {"sms": {"type": "twilio"}}}},
        })
        assert catalog.required_extras(root) == []

    def test_agent_model_providers_only_with_ai_enabled(self, tmp_path):
        agents = {
            "helper": {"model": "openai:gpt-5", "reviewer_model": "anthropic:claude-opus-5-5"},
            "custom": {"model": "my-provider:model-x"},
        }
        with_ai = _manifest_project(tmp_path / "ai", {"database": {"type": "sqlite"}, "modules": ["ai"]}, agents)
        (with_ai / "agents" / "broken.json").write_text("not json", encoding="utf-8")
        without_ai = _manifest_project(tmp_path / "no", {"database": {"type": "sqlite"}}, agents)
        assert catalog.required_extras(with_ai) == ["ai", "ai-anthropic", "ai-openai"]
        assert catalog.required_extras(without_ai) == []

    def test_unknown_module_and_provider_types_add_nothing(self, tmp_path):
        root = _manifest_project(tmp_path / "proj", {
            "database": {"type": "sqlite"},
            "modules": ["nope", "payments"],
            "payments": {"providers": {"main": {"type": "my_gateway"}}},
        })
        assert catalog.required_extras(root) == []


class TestCommands:
    def test_modules_json(self, project):
        result = run_cli(["modules", "--json"])
        assert result.exit_code == output.EXIT_OK
        rows = {m["name"]: m for m in result.envelope["data"]}
        assert rows["payments"]["enabled"] is True and rows["vector"]["enabled"] is False

    def test_outside_a_project_there_is_no_enabled_flag(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        rows = run_cli(["modules", "--json"]).envelope["data"]
        assert all("enabled" not in m for m in rows)

    def test_dir_must_be_a_project(self, tmp_path):
        result = run_cli(["modules", "--json", "--dir", str(tmp_path)])
        assert result.exit_code == output.EXIT_USAGE

    def test_module_and_provider_detail(self, project):
        assert run_cli(["modules", "vector", "--json"]).envelope["data"]["provider_kinds"][1]["name"] == "embedding"
        provider = run_cli(["providers", "payments", "square", "--json", "--extras", "payments-razorpay"]).envelope["data"]
        assert (provider["type"], provider["installed"]) == ("square", False)

    def test_unknown_module_exits_2(self, project):
        result = run_cli(["providers", "fax", "--json"])
        assert result.exit_code == output.EXIT_USAGE
        assert result.envelope["problems"][0]["code"] == assemble.UNKNOWN_MODULE

    def test_catalog_inside_and_outside_a_project(self, project, tmp_path, monkeypatch):
        assert "project" in run_cli(["catalog", "--json"]).envelope["data"]
        monkeypatch.chdir(tmp_path)
        assert "project" not in run_cli(["catalog", "--json"]).envelope["data"]

    def test_text_output(self, project):
        assert "payments" in run_cli(["modules"]).stdout
        assert "KIRAK_PAYMENT_<INSTANCE>_SECRET_KEY" in run_cli(["providers", "payments", "stripe"]).stdout

    def test_no_secret_leaks(self, project):
        for args in (["modules"], ["modules", "--json"], ["modules", "payments", "--json"],
                     ["providers", "payments"], ["providers", "payments", "stripe", "--json"],
                     ["catalog"], ["catalog", "--json"], ["providers", "nope", "--json"]):
            assert_no_leak(run_cli(args))


class TestEntryPointScan:
    """importlib.metadata.entry_points() reads the metadata of every installed package. The
    catalog asks for about 11 provider groups, and scanned once per group (0.8 s a catalog)."""

    @pytest.fixture
    def scans(self, monkeypatch):
        count = []
        real = assemble.importlib_metadata.entry_points

        def counting(*args, **kwargs):
            count.append(1)
            return real(*args, **kwargs)

        monkeypatch.setattr(assemble.importlib_metadata, "entry_points", counting)
        assemble._all_entry_points.cache_clear()
        yield count
        assemble._all_entry_points.cache_clear()

    def test_the_catalog_scans_the_installed_packages_once(self, scans):
        catalog.installed_catalog()
        assert len(scans) == 1

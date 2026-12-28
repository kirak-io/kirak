# SPDX-License-Identifier: Apache-2.0
"""Tests for the environment variable layer: every variable Kirak reads is declared,
env_requirements() and `kirak env`."""
import json
import os
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from kirak.catalog import assemble, specs
from kirak.catalog.env import ENV_MISSING, declared_secret_names, development_value, env_requirements
from kirak.catalog.specs import ai as ai_specs
from kirak.catalog.specs import core as core_specs
from kirak.cli import output
from tests.test_cli.leak_harness import (
    CANARY_DB_PASSWORD,
    CANARY_PROCESS_TOKEN,
    assert_no_leak,
    run_cli,
    secret_project,
)

PACKAGE_DIR = Path(__file__).resolve().parents[2] / "kirak"

# os.getenv("NAME"), os.environ.get("NAME"), os.environ["NAME"] -- with a literal name.
_LITERAL_READ = re.compile(r"""(?:getenv|environ\.get|environ\[)\(?\s*["']([A-Z][A-Z0-9_]*)["']""")
# The same calls with a computed name.
_COMPUTED_READ = re.compile(r"""(?:getenv|environ\.get)\(\s*(?!["'])([^)\s,]+)""")

# Files that read a variable whose name is computed, and why that name is declared.
_COMPUTED_READS = {
    "ai/agent_loader.py": "model provider keys: PROVIDER_KEY_VARS, declared by the model providers",
    "core/providers.py": "provider secrets: <PREFIX>_<INSTANCE>_<FIELD> from ProviderSpec.secrets",
    "auth/social/strategy.py": "social login secrets: SOCIAL_AUTH_<NAME>_<SETTING> for all providers",
    "auth/social/credentials.py": "social login client secret: SOCIAL_AUTH_<NAME>_SECRET, to report it missing",
    "core/crypto.py": "KEYS_ENV is KIRAK_AUTH_ENCRYPTION_KEYS, JWT_SECRET_ENV the JWT secret",
    "ai/mcp_toolsets.py": "external MCP toolset tokens: KIRAK_AI_TOOLSET_<NAME>_TOKEN",
    "integrations/integrations.py": "KEYRING_ENV is KIRAK_AUTH_ENCRYPTION_KEYS, declared by auth",
    "validation/manifest.py": "_INTEGRATION_KEYRING_ENV is KIRAK_AUTH_ENCRYPTION_KEYS, declared by auth",
    "storage/signing.py": "SIGNING_KEY_ENV is KIRAK_STORAGE_URL_SIGNING_KEY, FALLBACK_KEY_ENV the JWT secret",
    "cli/deploy/version_check.py": "SKIP_ENV_VAR is KIRAK_SKIP_VERSION_CHECK, a CLI variable",
    "cli/update_notice.py": "SKIP_ENV_VAR, NO_INPUT_ENV, CI_ENV and APPDATA: CLI variables",
    "cli/commands/run.py": "PORT_ENV is PORT, a CLI variable",
    "cli/auth/token_store.py": "API_KEY_ENV is KIRAK_API_KEY, a CLI variable",
    "cli/commands/login.py": "API_KEY_ENV is KIRAK_API_KEY, a CLI variable",
    "cli/deploy/errors.py": "API_KEY_ENV is KIRAK_API_KEY, a CLI variable",
    "cli/commands/deploy.py": "NO_INPUT_ENV is KIRAK_NO_INPUT, CI_ENV is CI, CLI variables",
    "docs/offline.py": "sets a placeholder for each required variable env_requirements lists",
}
# (cli/project.py copies the whole environment for the CLI's own use, and core/manifest.py
# looks for retired variables Kirak no longer reads; neither is a computed getenv.)


def _declared_names():
    names = {v.name for v in core_specs.ENV_VARS + core_specs.CLI_ENV_VARS + core_specs.AWS_ENV_VARS}
    for module in specs.MODULES:
        names |= {v.name for v in module.env_vars}
    for provider in ai_specs.MODEL_PROVIDERS:
        names |= set(provider.api_key_env)
    return names


class TestEveryReadIsDeclared:
    def _sources(self):
        for path in sorted(PACKAGE_DIR.rglob("*.py")):
            yield path.relative_to(PACKAGE_DIR).as_posix(), path.read_text(encoding="utf-8")

    def test_literal_reads(self):
        declared = _declared_names()
        undeclared = {}
        for rel, text in self._sources():
            for name in _LITERAL_READ.findall(text):
                if name not in declared:
                    undeclared.setdefault(name, []).append(rel)
        assert undeclared == {}, f"declare these in kirak/catalog/specs: {undeclared}"

    def test_computed_reads_are_known(self):
        found = {rel for rel, text in self._sources() if _COMPUTED_READ.search(text)}
        assert found == set(_COMPUTED_READS), f"new computed env read, declare it and list it here: {found}"

    def test_settings_classes(self):
        """pydantic-settings reads <env_prefix><FIELD> for every field."""
        from kirak.auth.config import AuthConfig
        from kirak.monitoring.config import MonitoringConfig
        declared = _declared_names()
        for cls in (AuthConfig, MonitoringConfig):
            prefix = cls.model_config["env_prefix"]
            for field in cls.model_fields:
                assert f"{prefix}{field}".upper() in declared, (cls.__name__, field)

    def test_encryption_key_constant(self):
        from kirak.core.crypto import KEYS_ENV
        assert KEYS_ENV in _declared_names()


class TestDeclarations:
    def test_every_declared_variable_is_described(self):
        for spec in core_specs.ENV_VARS + core_specs.CLI_ENV_VARS + tuple(v for m in specs.MODULES for v in m.env_vars):
            assert spec.purpose, spec.name

    def test_declared_secret_names(self):
        names = declared_secret_names()
        assert {"DB_PASSWORD", "KIRAK_AUTH_JWT_SECRET_KEY", "OPENAI_API_KEY"} <= names


def _project(tmp_path, manifest, agents=None):
    root = tmp_path / "p"
    root.mkdir(parents=True)
    (root / "kirak.json").write_text(json.dumps(manifest), encoding="utf-8")
    if agents:
        (root / "agents").mkdir()
        for name, data in agents.items():
            (root / "agents" / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")
    return root


def _names(variables):
    return [v["name"] for v in variables]


class TestEnvRequirements:
    def test_core_and_auth_always(self, tmp_path):
        variables, problems = env_requirements(_project(tmp_path, {}))
        assert _names(variables)[:3] == ["DB_PASSWORD", "KIRAK_REDIS_URL", "KIRAK_AUTH_JWT_SECRET_KEY"]
        assert problems == [] and all("set" not in v for v in variables)

    def test_module_variables_only_when_enabled(self, tmp_path):
        assert "KIRAK_MONITORING_INGESTION_KEY" not in _names(env_requirements(_project(tmp_path, {}))[0])
        enabled = env_requirements(_project(tmp_path / "x", {"modules": ["monitoring"]}))[0]
        assert "KIRAK_MONITORING_INGESTION_KEY" in _names(enabled)

    def test_encryption_keys_required_only_with_integrations(self, tmp_path):
        """auth reads KIRAK_AUTH_ENCRYPTION_KEYS with a default, integrations without one: one entry, required
        only when integrations is enabled."""
        name = "KIRAK_AUTH_ENCRYPTION_KEYS"
        alone = [v for v in env_requirements(_project(tmp_path, {}))[0] if v["name"] == name]
        assert len(alone) == 1 and alone[0]["required"] is False
        variables, problems = env_requirements(_project(tmp_path / "x", {"modules": ["integrations"]}), env_names=[])
        both = [v for v in variables if v["name"] == name]
        assert len(both) == 1 and both[0]["required"] is True
        assert both[0]["needed_by"] == "auth, integrations"
        assert any(p.path == name for p in problems)

    def test_tick_token_required_only_in_tick_mode(self, tmp_path):
        """Without it the tick route answers 404, so a tick-mode scheduler never runs a job."""
        name = "KIRAK_SCHEDULER_TICK_TOKEN"

        def required(manifest, where):
            return next(v for v in env_requirements(_project(where, manifest))[0] if v["name"] == name)["required"]

        assert required({"modules": ["scheduler"]}, tmp_path / "a") is False
        assert required({"modules": ["scheduler"], "scheduler": {"mode": "loops"}}, tmp_path / "b") is False
        assert required({"modules": ["scheduler"], "scheduler": {"mode": "tick"}}, tmp_path / "c") is True

    def test_azure_needs_a_connection_string_without_account_name(self, tmp_path):
        """The provider connects with a connection string or with account_name; without either it cannot start."""
        name = "KIRAK_STORAGE_MAIN_CONNECTION_STRING"

        def required(cfg, where):
            manifest = {"modules": ["storage"],
                        "storage": {"default_provider": "main", "providers": {"main": {"type": "azure", **cfg}}}}
            return next(v for v in env_requirements(_project(where, manifest))[0] if v["name"] == name)["required"]

        assert required({"container": "c"}, tmp_path / "a") is True
        assert required({"container": "c", "account_name": "acct"}, tmp_path / "b") is False

    def test_development_values_pass_the_startup_checks(self, tmp_path, monkeypatch):
        """kirak new writes these to .env: each must be a value Core accepts at startup."""
        from cryptography.fernet import Fernet
        from kirak.core import crypto
        variables, _ = env_requirements(_project(tmp_path, {"modules": ["integrations"]}))
        by_name = {v["name"]: development_value(v) for v in variables}
        Fernet(by_name["KIRAK_AUTH_VERIFICATION_KEY"].encode())
        monkeypatch.setenv(crypto.KEYS_ENV, by_name["KIRAK_AUTH_ENCRYPTION_KEYS"])
        crypto.check_keys()
        assert len(bytes.fromhex(by_name["KIRAK_AUTH_JWT_SECRET_KEY"])) == 32
        assert development_value(variables[0]) != development_value(variables[0])

    def test_provider_instances(self, tmp_path):
        manifest = {
            "modules": ["notifications", "payments"],
            "notifications": {"im": {"default_provider": "ops_slack", "providers": {"ops_slack": {"type": "slack"}}}},
            "payments": {"default_provider": "eu", "providers": {"eu": {"type": "stripe"}}},
        }
        variables = {v["name"]: v for v in env_requirements(_project(tmp_path, manifest))[0]}
        assert variables["KIRAK_NOTIFICATION_IM_OPS_SLACK_BOT_TOKEN"]["required"] is True
        assert variables["KIRAK_PAYMENT_EU_SECRET_KEY"]["needed_by"] == "payments.providers.eu (stripe)"
        assert variables["KIRAK_PAYMENT_EU_WEBHOOK_SECRET"]["required"] is False

    def test_disabled_module_provider_secrets_are_not_listed(self, tmp_path):
        manifest = {"payments": {"default_provider": "eu", "providers": {"eu": {"type": "stripe"}}}}
        assert "KIRAK_PAYMENT_EU_SECRET_KEY" not in _names(env_requirements(_project(tmp_path, manifest))[0])

    def test_third_party_provider_secrets(self, tmp_path, monkeypatch):
        cls = type("AcmeSms", (), {"SECRET_FIELDS": ("api_token",)})
        eps = {"kirak.notifications_sms_providers": [SimpleNamespace(name="acme", value="x:Y", load=lambda: cls)]}
        monkeypatch.setattr(assemble, "entry_points", lambda group: eps.get(group, []))
        manifest = {"modules": ["notifications"],
                    "notifications": {"sms": {"default_provider": "a", "providers": {"a": {"type": "acme"}}}}}
        assert "KIRAK_NOTIFICATION_SMS_A_API_TOKEN" in _names(env_requirements(_project(tmp_path, manifest))[0])

    def test_social_login_secrets(self, tmp_path):
        manifest = {"auth": {"social_providers": ["google-oauth2", "discord", "not-a-provider"]}}
        variables = {v["name"]: v for v in env_requirements(_project(tmp_path, manifest))[0]}
        assert variables["SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET"]["alternatives"] == []
        assert variables["SOCIAL_AUTH_DISCORD_SECRET"]["alternatives"] == []

    def test_social_login_secret_settings_are_optional(self, tmp_path):
        manifest = {"auth": {"social_providers": ["azuread-b2c-oauth2"]}}
        variables = {v["name"]: v for v in env_requirements(_project(tmp_path, manifest))[0]}
        assertion = variables["SOCIAL_AUTH_AZUREAD_B2C_OAUTH2_CLIENT_ASSERTION"]
        assert (assertion["required"], assertion["secret"]) == (False, True)
        assert variables["SOCIAL_AUTH_AZUREAD_B2C_OAUTH2_SECRET"]["required"] is True

    @pytest.mark.parametrize("manifest", [{}, {"auth": {}}, {"auth": {"social_providers": []}}])
    def test_no_social_provider_parses_no_backend(self, tmp_path, monkeypatch, manifest):
        social_backends = Mock(return_value={})
        monkeypatch.setattr("kirak.auth.social.discovery.social_backends", social_backends)
        env_requirements(_project(tmp_path, manifest))
        social_backends.assert_not_called()

    def test_ai_keys_from_default_model_and_agents(self, tmp_path):
        manifest = {"modules": ["ai"], "ai": {"default_model": "openai:gpt-4o-mini"}}
        agents = {"a": {"name": "a", "model": "anthropic:claude-x", "reviewer_model": "google-gla:gemini"}}
        variables = {v["name"]: v for v in env_requirements(_project(tmp_path, manifest, agents))[0]}
        assert {"OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY"} <= set(variables)
        assert variables["GOOGLE_API_KEY"]["alternatives"] == ["GEMINI_API_KEY"]

    def test_set_and_missing(self, tmp_path):
        manifest = {"modules": ["ai"], "ai": {"default_model": "google:gemini"}}
        variables, problems = env_requirements(_project(tmp_path, manifest), env_names={
            "KIRAK_AUTH_JWT_SECRET_KEY", "GEMINI_API_KEY",
        })
        by_name = {v["name"]: v for v in variables}
        assert by_name["KIRAK_AUTH_JWT_SECRET_KEY"]["set"] and by_name["GOOGLE_API_KEY"]["set"]
        assert [(p.code, p.message.split()[0]) for p in problems] == [(ENV_MISSING, "KIRAK_AUTH_VERIFICATION_KEY")]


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
    for name in ("KIRAK_AUTH_JWT_SECRET_KEY", "KIRAK_AUTH_VERIFICATION_KEY"):
        monkeypatch.delenv(name, raising=False)
    return root


class TestEnvCommand:
    def test_json_uses_the_project_env_file(self, project):
        result = run_cli(["env", "--json"])
        by_name = {v["name"]: v for v in result.envelope["data"]}
        # secret_project's .env sets these; the process environment does not
        assert by_name["KIRAK_PAYMENT_MAIN_SECRET_KEY"]["set"] is True
        assert by_name["KIRAK_AUTH_JWT_SECRET_KEY"]["set"] is True
        assert by_name["KIRAK_AUTH_VERIFICATION_KEY"]["set"] is False
        assert result.exit_code == output.EXIT_PROBLEMS
        assert result.envelope["problems"][0]["code"] == ENV_MISSING

    def test_env_names_file(self, project, tmp_path):
        names = tmp_path / "names.txt"
        names.write_text(f"# stored in Studio\nKIRAK_AUTH_JWT_SECRET_KEY\nKIRAK_AUTH_VERIFICATION_KEY={CANARY_DB_PASSWORD}\n"
                         "KIRAK_PAYMENT_MAIN_SECRET_KEY\n", encoding="utf-8")
        result = run_cli(["env", "--json", "--env-names-file", str(names)])
        assert result.exit_code == output.EXIT_OK, result.stdout
        assert CANARY_DB_PASSWORD not in result.stdout

    def test_an_empty_value_is_not_set(self, project):
        # .env.example ships `KEY=` lines; a copy of it must not look configured.
        with (project / ".env").open("a", encoding="utf-8") as env:
            env.write("\nKIRAK_AUTH_VERIFICATION_KEY=\n")
        by_name = {v["name"]: v for v in run_cli(["env", "--json"]).envelope["data"]}
        assert by_name["KIRAK_AUTH_VERIFICATION_KEY"]["set"] is False

    def test_a_later_empty_line_unsets_a_value_as_the_app_reads_it(self, project):
        with (project / ".env").open("a", encoding="utf-8") as env:
            env.write("\nKIRAK_AUTH_JWT_SECRET_KEY=\n")
        result = run_cli(["validate", "--json"])
        assert "KIRAK_AUTH_JWT_SECRET_KEY" in " ".join(p["message"] for p in result.envelope["problems"])

    def test_an_empty_value_in_the_names_file_is_not_set(self, project, tmp_path):
        names = tmp_path / "names.txt"
        names.write_text("KIRAK_AUTH_JWT_SECRET_KEY\nKIRAK_AUTH_VERIFICATION_KEY=\n", encoding="utf-8")
        by_name = {v["name"]: v for v in run_cli(["env", "--json", "--env-names-file", str(names)]).envelope["data"]}
        assert by_name["KIRAK_AUTH_JWT_SECRET_KEY"]["set"] is True
        assert by_name["KIRAK_AUTH_VERIFICATION_KEY"]["set"] is False

    @pytest.mark.parametrize("command", ["env", "validate", "catalog"])
    def test_a_missing_names_file_is_a_usage_error(self, project, tmp_path, command):
        result = run_cli([command, "--json", "--env-names-file", str(tmp_path / "nope.txt")])
        assert result.exit_code == output.EXIT_USAGE
        problem = result.envelope["problems"][0]
        assert problem["code"] == "bad_argument" and "nope.txt" in problem["message"]
        assert "Errno" not in problem["message"]

    def test_catalog_includes_the_env_list(self, project):
        data = run_cli(["catalog", "--json"]).envelope["data"]
        assert "KIRAK_PAYMENT_MAIN_SECRET_KEY" in _names(data["project"]["env"])

    def test_text_output(self, project):
        assert "KIRAK_PAYMENT_MAIN_SECRET_KEY" in run_cli(["env"]).stdout

    def test_not_a_project(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert run_cli(["env", "--json"]).exit_code == output.EXIT_USAGE

    def test_no_secret_leaks(self, project):
        for args in (["env"], ["env", "--json"], ["catalog", "--json"]):
            assert_no_leak(run_cli(args))

def test_aws_variables_are_documented():
    """AWS_ENV_VARS are not in `kirak env`; the AWS credentials page is where they are listed."""
    page = (PACKAGE_DIR.parent / "docs" / "reference" / "aws-credentials.md").read_text(encoding="utf-8")
    assert [v.name for v in core_specs.AWS_ENV_VARS if f"`{v.name}`" not in page] == []

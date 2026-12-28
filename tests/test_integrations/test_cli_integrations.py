# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""`kirak integrations list` and `check` read the project's files and the
environment, and never print a secret."""
import json

import httpx
import pytest
from typer.testing import CliRunner

from kirak.cli import _app
from kirak.integrations.providers import oauth2

RUNNER = CliRunner()


@pytest.fixture
def project(tmp_path, monkeypatch):
    (tmp_path / "kirak.json").write_text(json.dumps({
        "database": {"name": "app"},
        "base_url": "https://app.example",
        "modules": ["integrations"],
        "integrations": {"providers": {
            "github": {"type": "oauth2", "profile": "github", "client_id": "Iv1.cli"},
            "weather": {"type": "api_key", "base_url": "https://api.weather.example", "key_owner": "app"},
        }},
    }), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KIRAK_INTEGRATION_GITHUB_CLIENT_SECRET", "cli-secret-value")
    monkeypatch.delenv("KIRAK_INTEGRATION_WEATHER_API_KEY", raising=False)
    return tmp_path


def test_check_sends_the_projects_callback_url(project, monkeypatch):
    """The probe carries the callback registered with the provider, built from kirak.json's base_url."""
    sent = {}

    async def answer(method, url, **kwargs):
        sent.update(kwargs.get("data") or {})
        return httpx.Response(400, json={"error": "bad_verification_code"})

    monkeypatch.setattr(oauth2, "http_request", answer)
    result = RUNNER.invoke(_app, ["integrations", "check", "github", "--json"])
    assert json.loads(result.output)["data"]["status"] == "ok", result.output
    assert sent["redirect_uri"] == "https://app.example/integrations/github/callback"


def test_list_shows_each_instance_and_whether_its_secret_is_set(project):
    result = RUNNER.invoke(_app, ["integrations", "list", "--json"])
    assert result.exit_code == 0, result.output
    rows = {row["name"]: row for row in json.loads(result.output)["data"]["integrations"]}
    assert rows["github"]["profile"] == "github"
    assert {field: s["set"] for field, s in rows["github"]["secrets"].items()} == {
        "client_secret": True, "webhook_secret": False}
    assert {field: s["set"] for field, s in rows["weather"]["secrets"].items()} == {"api_key": False}
    github = rows["github"]["secrets"]["client_secret"]
    assert github["env_var"] == "KIRAK_INTEGRATION_GITHUB_CLIENT_SECRET" and github["required"] is True
    # PROF-SECRETS: the profile's own name for the secret, and where to get it.
    assert github["label"] == "Client secret" and github["where"].startswith("GitHub > Settings")


def test_list_never_prints_a_secret_value(project):
    result = RUNNER.invoke(_app, ["integrations", "list"])
    assert result.exit_code == 0
    assert "cli-secret-value" not in result.output
    assert "client_secret set" in result.output and "api_key NOT SET" in result.output


def test_check_reports_the_instance_credentials(project, monkeypatch):
    async def accepted(*args, **kwargs):
        return httpx.Response(400, json={"error": "invalid_grant"})

    monkeypatch.setattr(oauth2, "http_request", accepted)
    result = RUNNER.invoke(_app, ["integrations", "check", "github", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)["data"]
    assert data["status"] == "ok" and data["name"] == "github"
    assert "cli-secret-value" not in result.output


def test_check_exits_1_when_the_provider_refuses_the_client(project, monkeypatch):
    async def refused(*args, **kwargs):
        return httpx.Response(401, json={"error": "invalid_client"})

    monkeypatch.setattr(oauth2, "http_request", refused)
    result = RUNNER.invoke(_app, ["integrations", "check", "github"])
    assert result.exit_code == 1
    assert "failed" in result.output


def _secrets_project(root, monkeypatch):
    (root / "kirak.json").write_text(json.dumps({
        "database": {"name": "app"},
        "modules": ["integrations"],
        "integrations": {"providers": {
            "github": {"type": "oauth2", "profile": "github", "client_id": "Iv1.cli"},
            "google": {"type": "oauth2", "profile": "google", "client_id": "g.cli"},
            "plain": {"type": "oauth2", "client_id": "p", "authorize_url": "https://p.example/a",
                      "token_url": "https://p.example/t", "base_url": "https://p.example"},
            "weather": {"type": "api_key", "base_url": "https://api.weather.example", "key_owner": "app"},
            "mine": {"type": "api_key", "base_url": "https://api.mine.example", "key_owner": "user"},
        }},
    }), encoding="utf-8")
    monkeypatch.chdir(root)
    for name in ("GITHUB", "GOOGLE", "PLAIN"):
        monkeypatch.delenv(f"KIRAK_INTEGRATION_{name}_CLIENT_SECRET", raising=False)
    return root


class TestSecretsEachInstanceReads:
    """The secrets listed are the ones the instance reads, required when calls fail without them."""

    def test_kirak_env_lists_the_secrets_each_instance_reads(self, tmp_path, monkeypatch):
        from kirak.catalog.env import env_requirements

        root = _secrets_project(tmp_path, monkeypatch)
        variables, _ = env_requirements(root)
        listed = {v["name"]: v["required"] for v in variables if v["name"].startswith("KIRAK_INTEGRATION_")}
        assert listed == {
            "KIRAK_INTEGRATION_GITHUB_CLIENT_SECRET": True,
            "KIRAK_INTEGRATION_GITHUB_WEBHOOK_SECRET": False,   # the github profile signs webhooks with it
            "KIRAK_INTEGRATION_GOOGLE_CLIENT_SECRET": True,
            "KIRAK_INTEGRATION_PLAIN_CLIENT_SECRET": True,
            "KIRAK_INTEGRATION_WEATHER_API_KEY": True,          # key_owner app: every call needs it
        }                                                       # key_owner user: users save their own

    def test_list_shows_the_same_secrets(self, tmp_path, monkeypatch):
        _secrets_project(tmp_path, monkeypatch)
        result = RUNNER.invoke(_app, ["integrations", "list", "--json"])
        assert result.exit_code == 0, result.output
        rows = {row["name"]: set(row["secrets"]) for row in json.loads(result.output)["data"]["integrations"]}
        assert rows == {"github": {"client_secret", "webhook_secret"}, "google": {"client_secret"},
                        "plain": {"client_secret"}, "weather": {"api_key"}, "mine": set()}


class TestDotEnv:
    """`kirak integrations` reads the project's .env, as the app and `kirak validate` do."""

    def test_list_sees_a_secret_set_in_dot_env(self, project, monkeypatch):
        monkeypatch.delenv("KIRAK_INTEGRATION_GITHUB_CLIENT_SECRET")
        (project / ".env").write_text("KIRAK_INTEGRATION_GITHUB_CLIENT_SECRET=from-dot-env\n", encoding="utf-8")
        result = RUNNER.invoke(_app, ["integrations", "list", "--json"])
        rows = {row["name"]: row for row in json.loads(result.output)["data"]["integrations"]}
        assert rows["github"]["secrets"]["client_secret"]["set"] is True
        assert "from-dot-env" not in result.output

    def test_check_uses_a_secret_set_in_dot_env(self, project, monkeypatch):
        sent = {}

        async def accepted(*args, **kwargs):
            sent.update(kwargs)
            return httpx.Response(400, json={"error": "invalid_grant"})

        monkeypatch.delenv("KIRAK_INTEGRATION_GITHUB_CLIENT_SECRET")
        (project / ".env").write_text("KIRAK_INTEGRATION_GITHUB_CLIENT_SECRET=from-dot-env\n", encoding="utf-8")
        monkeypatch.setattr(oauth2, "http_request", accepted)
        result = RUNNER.invoke(_app, ["integrations", "check", "github", "--json"])
        assert json.loads(result.output)["data"]["status"] == "ok", result.output
        assert "from-dot-env" in repr(sent)
        assert "from-dot-env" not in result.output


def test_check_of_an_unknown_name_is_a_usage_error(project):
    """A problem code and exit 2, not a traceback."""
    result = RUNNER.invoke(_app, ["integrations", "check", "nope", "--json"])
    assert result.exit_code == 2, result.output
    envelope = json.loads(result.output)
    assert envelope["data"] is None
    assert [p["code"] for p in envelope["problems"]] == ["integration_not_declared"]
    assert "nope" in envelope["problems"][0]["message"]


def test_check_of_an_unknown_name_without_json_says_so(project):
    result = RUNNER.invoke(_app, ["integrations", "check", "nope"])
    assert result.exit_code == 2
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "No integration named 'nope'" in result.stderr


def test_check_of_a_name_with_an_unknown_type_is_a_usage_error(project):
    data = json.loads((project / "kirak.json").read_text(encoding="utf-8"))
    data["integrations"]["providers"]["odd"] = {"type": "saml", "base_url": "https://x.example"}
    (project / "kirak.json").write_text(json.dumps(data), encoding="utf-8")
    result = RUNNER.invoke(_app, ["integrations", "check", "odd", "--json"])
    assert result.exit_code == 2, result.output
    assert [p["code"] for p in json.loads(result.output)["problems"]] == ["integration_type_unknown"]


def test_a_refused_check_is_a_problem_with_its_code(project, monkeypatch):
    async def refused(*args, **kwargs):
        return httpx.Response(401, json={"error": "invalid_client"})

    monkeypatch.setattr(oauth2, "http_request", refused)
    result = RUNNER.invoke(_app, ["integrations", "check", "github", "--json"])
    assert result.exit_code == 1
    envelope = json.loads(result.output)
    assert envelope["data"]["status"] == "failed"
    assert [p["code"] for p in envelope["problems"]] == ["credentials_invalid"]

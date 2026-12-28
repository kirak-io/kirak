# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The bundled profiles validate, the placeholder and host rules hold, the
merge gives kirak.json the last word, and a project's profile files are loaded and checked."""
import copy
import json
import logging
from types import SimpleNamespace

import pytest

from kirak.catalog import assemble
from kirak.core.exceptions import ConfigurationError
from kirak.core.problems import WARNING
from kirak.integrations import IntegrationsModule
from kirak.integrations.profile_files import (
    PROFILE_INVALID,
    PROFILE_OVERRIDES_BUNDLED,
    PROFILE_PLACEHOLDER,
    PROFILE_UNKNOWN,
    find_profile,
    packaged_profiles,
    profile_problems,
    project_profiles,
    read_json,
)
from kirak.integrations.profile_rules import bad_host_entry, fill, host_allowed, merge, placeholders
from kirak.validation import validate_project
from tests.test_validation.test_validate import ALL_EXTRAS, _codes, _project

KEYRING = "KIRAK_AUTH_ENCRYPTION_KEYS"
BUNDLED = {"github", "google", "microsoft", "slack", "notion", "hubspot", "salesforce", "shopify", "jira",
           "confluence", "xero", "quickbooks", "dropbox", "airtable", "mailchimp"}


def _acme(**overrides):
    profile = {
        "profile_version": 1,
        "name": "acme",
        "title": "Acme",
        "docs_url": "https://docs.acme.example",
        "auth": {
            "type": "oauth2",
            "authorize_url": "https://{settings.tenant}.acme.example/authorize",
            "token_url": "https://{settings.tenant}.acme.example/token",
        },
        "api": {"base_url": "https://api.acme.example"},
        "secrets": {"client_secret": {"label": "Client secret", "where": "Developer console > your app"}},
        "settings": {"tenant": {"description": "The Acme tenant name.", "pattern": "^[a-z][a-z0-9-]{0,30}$"}},
    }
    profile.update(overrides)
    return profile


def _write_profile(root, name, data):
    directory = root / "integrations"
    directory.mkdir(exist_ok=True)
    (directory / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")


def _integrations(tmp_path, providers, profiles=None):
    root = _project(tmp_path, manifest={
        "modules": ["integrations"],
        "integrations": {"providers": providers},
    })
    for name, data in (profiles or {}).items():
        _write_profile(root, name, data)
    return root


def _validate(root):
    return validate_project(root, available_extras=set(ALL_EXTRAS) | {"integrations"})


@pytest.fixture
def keyring(monkeypatch):
    monkeypatch.setenv(KEYRING, "MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTIzNDU2Nzg5MDE=")


class TestBundledProfiles:
    def test_the_fifteen_profiles_are_bundled(self):
        assert set(packaged_profiles()) == BUNDLED

    @pytest.mark.parametrize("name", sorted(BUNDLED))
    def test_each_bundled_profile_validates(self, name):
        data = packaged_profiles()[name]
        assert profile_problems(data, f"{name}.json") == []

    def test_the_catalog_lists_the_fifteen(self):
        names = [profile["name"] for profile in assemble.integration_profiles()]
        assert names == sorted(BUNDLED)

    def test_microsoft_tenant_is_a_placeholder_that_defaults_to_common(self):
        module = IntegrationsModule.__new__(IntegrationsModule)
        module._kirak_instance = None
        effective = module.effective_config({"name": "outlook", "profile": "microsoft"})
        assert "{settings.tenant}" in effective["authorize_url"]
        assert packaged_profiles()["microsoft"]["settings"]["tenant"]["default"] == "common"

    def test_google_reaches_sheets_and_gmail(self):
        module = IntegrationsModule.__new__(IntegrationsModule)
        module._kirak_instance = None
        effective = module.effective_config({"name": "google", "profile": "google"})
        assert set(effective["allowed_hosts"]) == {"sheets.googleapis.com", "gmail.googleapis.com"}

    def test_microsoft_knows_the_scope_that_creates_events(self):
        assert "Calendars.ReadWrite" in packaged_profiles()["microsoft"]["scopes"]["known"]


class TestPlaceholders:
    def test_each_kind_is_found(self):
        text = "https://{settings.tenant}.example.com/{connect.shop}/{connection.team_id}"
        assert placeholders(text) == [("settings", "tenant"), ("connect", "shop"), ("connection", "team_id")]

    def test_a_value_is_filled_in(self):
        declared = {"settings": {"tenant": {"pattern": "^[a-z]+$"}}}
        assert fill("https://{settings.tenant}.x", {"settings": {"tenant": "acme"}}, declared) == "https://acme.x"

    def test_a_missing_value_is_refused(self):
        with pytest.raises(ConfigurationError, match="settings.tenant"):
            fill("https://{settings.tenant}.x", {}, {"settings": {"tenant": {"pattern": "^[a-z]+$"}}})

    def test_a_value_that_fails_its_pattern_is_refused(self):
        declared = {"settings": {"tenant": {"pattern": "^[a-z]+$"}}}
        with pytest.raises(ConfigurationError, match="does not match"):
            fill("https://{settings.tenant}.x", {"settings": {"tenant": "evil.com/"}}, declared)

    def test_an_undeclared_key_is_a_problem(self):
        data = _acme(settings={})
        codes = [p.code for p in profile_problems(data, "acme.json")]
        assert PROFILE_PLACEHOLDER in codes

    def test_a_placeholder_without_a_pattern_is_a_problem(self):
        data = _acme(settings={"tenant": {"description": "The tenant."}})
        messages = [p.message for p in profile_problems(data, "acme.json") if p.code == PROFILE_PLACEHOLDER]
        assert messages and "needs a pattern" in messages[0]


class TestHostRules:
    def test_an_exact_host_is_allowed(self):
        assert host_allowed("https://api.example.com/v1", ["api.example.com"])

    def test_a_subdomain_is_allowed_by_a_wildcard(self):
        assert host_allowed("https://shop.example.com/", ["*.example.com"])

    def test_the_apex_is_not_allowed_by_its_wildcard(self):
        assert not host_allowed("https://example.com/", ["*.example.com"])

    def test_another_host_is_refused(self):
        assert not host_allowed("https://evil.example.org/", ["*.example.com", "api.example.com"])

    def test_a_bare_star_allows_nothing(self):
        assert not host_allowed("https://api.example.com/", ["*"])

    def test_a_bare_star_entry_is_refused(self):
        assert bad_host_entry("*") is not None

    def test_a_wildcard_in_the_middle_is_refused(self):
        assert bad_host_entry("api.*.com") is not None

    def test_a_leading_wildcard_is_accepted(self):
        assert bad_host_entry("*.example.com") is None


class TestMerge:
    PROFILE = {
        "api": {"base_url": "https://api.acme.example", "allowed_hosts": ["uploads.acme.example"]},
        "auth": {"authorize_url": "https://acme.example/authorize", "token_url": "https://acme.example/token",
                 "pkce": False},
        "scopes": {"default": ["read", "write"], "offline": "offline_access"},
    }

    def test_scope_in_kirak_json_replaces_the_default(self):
        effective = merge(self.PROFILE, {"scope": "read:items"})
        assert effective["scopes"] == ["read:items", "offline_access"]

    def test_the_default_scopes_are_used_without_a_scope(self):
        assert merge(self.PROFILE, {})["scopes"] == ["read", "write", "offline_access"]

    def test_the_offline_scope_is_not_added_twice(self):
        effective = merge(self.PROFILE, {"scope": "read offline_access"})
        assert effective["scopes"] == ["read", "offline_access"]

    def test_allowed_hosts_add_to_the_profile_list(self):
        effective = merge(self.PROFILE, {"allowed_hosts": ["cdn.acme.example", "uploads.acme.example"]})
        assert effective["allowed_hosts"] == ["uploads.acme.example", "cdn.acme.example"]

    def test_pkce_comes_from_the_profile_when_kirak_json_is_silent(self):
        assert merge(self.PROFILE, {})["pkce"] is False

    def test_pkce_in_kirak_json_wins(self):
        assert merge(self.PROFILE, {"pkce": True})["pkce"] is True

    def test_pkce_defaults_to_true(self):
        assert merge({}, {})["pkce"] is True

    def test_kirak_json_urls_win_over_the_profile(self):
        effective = merge(self.PROFILE, {"token_url": "https://override.example/token"})
        assert effective["token_url"] == "https://override.example/token"

    def test_api_key_placement_comes_from_the_profile_unless_kirak_json_sets_it(self):
        profile = {"auth": {"type": "api_key", "key": {"in": "header", "name": "X-Api-Key"}}}
        assert merge(profile, {})["key"] == {"in": "header", "name": "X-Api-Key"}
        assert merge(profile, {"auth": {"in": "query", "name": "api_key"}})["key"] == {"in": "query", "name": "api_key"}


class TestProjectProfiles:
    def test_a_project_profile_is_loaded_by_its_file_name(self, tmp_path):
        root = tmp_path / "proj"
        root.mkdir()
        _write_profile(root, "acme", _acme())
        profiles, problems = project_profiles(root)
        assert list(profiles) == ["acme"] and problems == []

    def test_the_name_must_match_the_file_name(self, tmp_path):
        root = tmp_path / "proj"
        root.mkdir()
        _write_profile(root, "acme", _acme(name="other"))
        profiles, problems = project_profiles(root)
        assert profiles == {}
        assert [p.code for p in problems] == [PROFILE_INVALID]
        assert "file name must be the profile name" in problems[0].message

    def test_a_bundled_name_is_overridden_with_a_warning(self, tmp_path):
        root = tmp_path / "proj"
        root.mkdir()
        _write_profile(root, "github", _acme(name="github"))
        profiles, problems = project_profiles(root)
        assert list(profiles) == ["github"]
        assert [(p.code, p.severity) for p in problems] == [(PROFILE_OVERRIDES_BUNDLED, WARNING)]

    def test_a_schema_error_names_the_field(self, tmp_path):
        root = tmp_path / "proj"
        root.mkdir()
        _write_profile(root, "acme", _acme(title=""))
        _, problems = project_profiles(root)
        assert [p.code for p in problems] == [PROFILE_INVALID]
        assert problems[0].message.startswith("integrations/acme.json: title:")

    def test_a_file_that_is_not_json_is_reported(self, tmp_path):
        root = tmp_path / "proj"
        (root / "integrations").mkdir(parents=True)
        (root / "integrations" / "acme.json").write_text("{not json", encoding="utf-8")
        _, problems = project_profiles(root)
        assert [p.code for p in problems] == ["invalid_json"]

    def test_the_override_is_used_at_runtime_and_logged(self, tmp_path, caplog):
        root = tmp_path / "proj"
        root.mkdir()
        (root / "kirak.json").write_text("{}", encoding="utf-8")
        override = _acme(name="github", api={"base_url": "https://api.override.example"})
        _write_profile(root, "github", override)
        module = IntegrationsModule.__new__(IntegrationsModule)
        module._kirak_instance = SimpleNamespace(manifest=SimpleNamespace(_path=str(root / "kirak.json")))
        with caplog.at_level(logging.INFO, logger="kirak.integrations"):
            effective = module.effective_config({"name": "gh", "profile": "github"})
        assert effective["base_url"] == "https://api.override.example"
        assert "in place of the bundled 'github' profile" in caplog.text

    def test_validate_warns_about_the_override(self, tmp_path, keyring):
        root = _integrations(tmp_path, {}, profiles={"github": _acme(name="github")})
        problems = _validate(root)
        assert PROFILE_OVERRIDES_BUNDLED in _codes(problems, "warning")
        assert PROFILE_OVERRIDES_BUNDLED not in _codes(problems, "error")

    def test_find_profile_prefers_the_project_file(self):
        assert find_profile("github", {"github": {"name": "github", "title": "Mine"}})["title"] == "Mine"

    def test_find_profile_falls_back_to_the_bundle(self):
        assert find_profile("github", {"acme": {"name": "acme"}})["title"] == "GitHub"
        assert find_profile("github")["title"] == "GitHub"
        assert find_profile("nope", {}) is None

    def test_read_json_reports_a_missing_file(self, tmp_path):
        data, failure = read_json(tmp_path / "missing.json")
        assert data is None and failure


class TestValidateProfiles:
    def test_an_unknown_profile_is_an_error(self, tmp_path, keyring):
        root = _integrations(tmp_path, {"acme": {"type": "oauth2", "client_id": "x", "profile": "nope"}})
        assert PROFILE_UNKNOWN in _codes(_validate(root), "error")

    def test_a_profile_setting_without_a_default_must_be_given(self, tmp_path, keyring):
        root = _integrations(tmp_path, {"acme": {"type": "oauth2", "client_id": "x", "profile": "acme"}},
                             profiles={"acme": _acme()})
        assert "integration_setting_missing" in _codes(_validate(root), "error")

    def test_a_setting_that_fails_its_pattern_is_an_error(self, tmp_path, keyring):
        instance = {"type": "oauth2", "client_id": "x", "profile": "acme", "settings": {"tenant": "Not Valid!"}}
        root = _integrations(tmp_path, {"acme": instance}, profiles={"acme": _acme()})
        assert "integration_setting_invalid" in _codes(_validate(root), "error")

    def test_a_setting_that_matches_passes(self, tmp_path, keyring):
        instance = {"type": "oauth2", "client_id": "x", "profile": "acme", "settings": {"tenant": "contoso"}}
        root = _integrations(tmp_path, {"acme": instance}, profiles={"acme": _acme()})
        problems = _validate(root)
        assert not {"integration_setting_missing", "integration_setting_invalid"} & set(_codes(problems))

    def test_a_setting_the_profile_does_not_declare_is_a_warning(self, tmp_path, keyring):
        instance = {"type": "oauth2", "client_id": "x", "profile": "acme",
                    "settings": {"tenant": "contoso", "color": "red"}}
        root = _integrations(tmp_path, {"acme": instance}, profiles={"acme": _acme()})
        assert "integration_setting_unknown" in _codes(_validate(root), "warning")

    def test_a_broken_project_profile_fails_validate_with_its_field(self, tmp_path, keyring):
        broken = copy.deepcopy(_acme())
        broken["api"] = {}
        root = _integrations(tmp_path, {}, profiles={"acme": broken})
        problems = _validate(root)
        assert PROFILE_INVALID in _codes(problems, "error")
        assert any("api" in p.message for p in problems if p.code == PROFILE_INVALID)

    def test_a_base_url_is_needed_without_a_profile(self, tmp_path, keyring):
        instance = {"type": "oauth2", "client_id": "x", "authorize_url": "https://a.example/authorize",
                    "token_url": "https://a.example/token"}
        root = _integrations(tmp_path, {"acme": instance})
        assert "provider_setting_missing" in _codes(_validate(root), "error")

    def test_a_bundled_profile_needs_no_file(self, tmp_path, keyring):
        root = _integrations(tmp_path, {"gh": {"type": "oauth2", "client_id": "x", "profile": "github"}})
        assert _codes(_validate(root), "error") == []


def test_the_jira_verify_request_needs_only_the_default_scopes():
    """/rest/api/3/myself needs read:jira-user, which the defaults do not ask for, so every default Jira
    connection checked verified: false; serverInfo answers 200 with read:jira-work."""
    jira = packaged_profiles()["jira"]
    assert jira["scopes"]["default"] == ["read:jira-work"]
    assert jira["verify"] == {"method": "GET", "path": "/rest/api/3/serverInfo"}


def _header_profile(connection):
    return {"profile_version": 1, "name": "hdr", "title": "Hdr", "docs_url": "https://docs.hdr.example",
            "auth": {"type": "oauth2", "authorize_url": "https://a.hdr.example/auth", "token_url": "https://a.hdr.example/t"},
            "api": {"base_url": "https://api.hdr.example", "default_headers": {"x-tenant": "{connection.tenant_id}"}},
            "connection": connection, "secrets": {"client_secret": {"label": "Client secret", "where": "Developer console > your app"}}}


@pytest.mark.parametrize("connection, expected", [
    ({}, "does not declare"),
    ({"tenant_id": {"from": "token", "path": "tenant"}}, "needs a pattern"),
])
def test_a_header_placeholder_follows_the_url_rules(connection, expected):
    """A value in a header must be declared with a pattern, as in a URL."""
    problems = profile_problems(_header_profile(connection), "integrations/hdr.json")
    assert [p.code for p in problems] == ["integration_profile_placeholder"]
    assert expected in problems[0].message


def test_a_declared_header_placeholder_is_accepted():
    connection = {"tenant_id": {"from": "token", "path": "tenant", "pattern": "^[0-9a-f-]{36}$"}}
    assert profile_problems(_header_profile(connection), "integrations/hdr.json") == []


def _param_profile(connection, api=None):
    return {"profile_version": 1, "name": "prm", "title": "Prm", "docs_url": "https://docs.prm.example",
            "auth": {"type": "oauth2", "authorize_url": "https://a.prm.example/auth", "token_url": "https://a.prm.example/t"},
            "api": api or {"base_url": "https://api.prm.example",
                          "default_params": {"organization_id": "{connection.org_id}"}},
            "connection": connection, "secrets": {"client_secret": {"label": "Client secret", "where": "Developer console > your app"}}}


def test_a_default_param_placeholder_follows_the_url_rules():
    """api.default_params is filled and checked like api.default_headers."""
    problems = profile_problems(_param_profile({"org_id": {"from": "token", "path": "org"}}),
                                "integrations/prm.json")
    assert [p.code for p in problems] == ["integration_profile_placeholder"]
    assert "needs a pattern or a map" in problems[0].message


def test_a_declared_default_param_placeholder_is_accepted():
    connection = {"org_id": {"from": "token", "path": "org", "pattern": "^[0-9]+$"}}
    assert profile_problems(_param_profile(connection), "integrations/prm.json") == []


def test_a_default_param_may_not_use_connect_after_the_connect():
    """default_params is used on every call, long after the connect call's own values are gone."""
    connection = {"org_id": {"from": "connect", "key": "org", "pattern": "^[0-9]+$"}}
    api = {"base_url": "https://api.prm.example", "default_params": {"organization_id": "{connect.org}"}}
    problems = profile_problems(_param_profile(connection, api), "integrations/prm.json")
    assert "integration_profile_connect_after_connect" in [p.code for p in problems]


def test_a_mapped_connection_value_needs_no_pattern():
    """A closed map stands in for a pattern wherever a connection value is used in a URL."""
    connection = {"api_host": {"from": "callback", "key": "location",
                               "map": {"eu": "api.example.eu", "us": "api.example.com"}}}
    api = {"base_url": "https://{connection.api_host}/v1"}
    assert profile_problems(_param_profile(connection, api), "integrations/prm.json") == []


def test_a_connection_value_may_not_have_both_a_pattern_and_a_map():
    connection = {"api_host": {"from": "callback", "key": "location", "pattern": "^[a-z.]+$",
                               "map": {"eu": "api.example.eu"}}}
    api = {"base_url": "https://{connection.api_host}/v1"}
    problems = profile_problems(_param_profile(connection, api), "integrations/prm.json")
    assert [p.code for p in problems] == [PROFILE_INVALID]


def test_an_empty_map_is_refused():
    connection = {"api_host": {"from": "callback", "key": "location", "map": {}}}
    api = {"base_url": "https://{connection.api_host}/v1"}
    problems = profile_problems(_param_profile(connection, api), "integrations/prm.json")
    assert [p.code for p in problems] == [PROFILE_INVALID]

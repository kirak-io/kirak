# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""An integration that names a profile may leave out `type`: the profile's auth.type sets it, for the runtime,
kirak validate and the catalog alike. Without a profile it is required; a type that differs is an error."""
import json
from types import SimpleNamespace

import pytest

from kirak.catalog.env import env_requirements
from kirak.core.manifest import load_manifest
from kirak.integrations import IntegrationsModule
from kirak.integrations.profile_files import (
    INSTANCE_TYPE_MISMATCH,
    INSTANCE_TYPE_MISSING,
    PROFILE_UNKNOWN,
    fill_instance_types,
)
from tests.test_integrations.test_profiles import KEYRING, _acme, _integrations, _validate
from tests.test_validation.test_validate import _codes


@pytest.fixture
def keyring(monkeypatch):
    monkeypatch.setenv(KEYRING, "MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTIzNDU2Nzg5MDE=")


def _manifest(providers):
    return {"modules": ["integrations"], "integrations": {"providers": providers}}


class TestFill:
    def test_the_type_comes_from_a_bundled_profile(self, tmp_path):
        filled, problems = fill_instance_types(_manifest({"gh": {"profile": "github", "client_id": "x"}}), tmp_path)
        assert problems == []
        assert filled["integrations"]["providers"]["gh"]["type"] == "oauth2"

    def test_the_type_comes_from_a_project_profile(self, tmp_path):
        root = _integrations(tmp_path, {}, profiles={"acme": _acme()})
        filled, problems = fill_instance_types(_manifest({"acme": {"profile": "acme"}}), root)
        assert problems == []
        assert filled["integrations"]["providers"]["acme"]["type"] == "oauth2"

    def test_the_manifest_passed_in_is_not_changed(self, tmp_path):
        manifest = _manifest({"gh": {"profile": "github", "client_id": "x"}})
        fill_instance_types(manifest, tmp_path)
        assert "type" not in manifest["integrations"]["providers"]["gh"]

    def test_a_matching_type_is_accepted(self, tmp_path):
        _, problems = fill_instance_types(_manifest({"gh": {"type": "oauth2", "profile": "github"}}), tmp_path)
        assert problems == []

    def test_a_type_that_differs_from_the_profile_is_an_error(self, tmp_path):
        _, problems = fill_instance_types(_manifest({"gh": {"type": "api_key", "profile": "github"}}), tmp_path)
        assert [p.code for p in problems] == [INSTANCE_TYPE_MISMATCH]
        assert "integrations.providers.gh.type" in problems[0].path

    def test_no_type_and_no_profile_is_an_error(self, tmp_path):
        _, problems = fill_instance_types(_manifest({"crm": {"client_id": "x"}}), tmp_path)
        assert [p.code for p in problems] == [INSTANCE_TYPE_MISSING]

    def test_no_type_and_an_unknown_profile_is_an_error(self, tmp_path):
        _, problems = fill_instance_types(_manifest({"crm": {"profile": "nope"}}), tmp_path)
        assert [p.code for p in problems] == [PROFILE_UNKNOWN]

    def test_a_manifest_without_integrations_is_returned_as_is(self, tmp_path):
        manifest = {"modules": []}
        assert fill_instance_types(manifest, tmp_path) == (manifest, [])


class TestValidate:
    def test_a_profile_without_a_type_validates(self, tmp_path, keyring):
        root = _integrations(tmp_path, {"gh": {"profile": "github", "client_id": "x"}})
        assert _codes(_validate(root), "error") == []

    def test_no_type_and_no_profile_is_reported(self, tmp_path, keyring):
        instance = {"client_id": "x", "base_url": "https://api.example", "authorize_url": "https://a.example/a",
                    "token_url": "https://a.example/t"}
        root = _integrations(tmp_path, {"crm": instance})
        assert INSTANCE_TYPE_MISSING in _codes(_validate(root), "error")

    def test_a_mismatch_is_reported(self, tmp_path, keyring):
        root = _integrations(tmp_path, {"gh": {"type": "api_key", "profile": "github"}})
        assert INSTANCE_TYPE_MISMATCH in _codes(_validate(root), "error")

    def test_an_unknown_profile_without_a_type_is_reported_once(self, tmp_path, keyring):
        root = _integrations(tmp_path, {"crm": {"profile": "nope", "client_id": "x"}})
        codes = _codes(_validate(root))
        assert codes.count(PROFILE_UNKNOWN) == 1
        assert "unknown_provider_type" not in codes

    def test_the_client_secret_is_listed_without_a_type(self, tmp_path):
        root = _integrations(tmp_path, {"gh": {"profile": "github", "client_id": "x"}})
        names = [v["name"] for v in env_requirements(root)[0]]
        assert "KIRAK_INTEGRATION_GH_CLIENT_SECRET" in names


class TestCli:
    def test_integrations_list_takes_the_type_from_the_profile(self, tmp_path, monkeypatch):
        from typer.testing import CliRunner

        from kirak.cli import _app

        (tmp_path / "kirak.json").write_text(json.dumps({
            "database": {"name": "app"}, **_manifest({"gh": {"profile": "github", "client_id": "x"}})}),
            encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("KIRAK_INTEGRATION_GH_CLIENT_SECRET", "s")
        result = CliRunner().invoke(_app, ["integrations", "list", "--json"])
        assert result.exit_code == 0, result.output
        [row] = json.loads(result.output)["data"]["integrations"]
        assert row["type"] == "oauth2" and row["secrets"]["client_secret"]["set"] is True


class TestRuntime:
    def _project(self, tmp_path, providers):
        (tmp_path / "kirak.json").write_text(json.dumps({"database": {"name": "app"}, **_manifest(providers)}),
                                             encoding="utf-8")
        return tmp_path

    def test_load_manifest_fills_the_type(self, tmp_path):
        manifest = load_manifest(self._project(tmp_path, {"gh": {"profile": "github", "client_id": "x"}}))
        assert manifest.integrations.providers["gh"]["type"] == "oauth2"

    def test_load_manifest_refuses_a_mismatch(self, tmp_path):
        with pytest.raises(ValueError, match="profile 'github' is oauth2"):
            load_manifest(self._project(tmp_path, {"gh": {"type": "api_key", "profile": "github"}}))

    def test_load_manifest_refuses_no_type_and_no_profile(self, tmp_path):
        with pytest.raises(ValueError, match="needs 'type'"):
            load_manifest(self._project(tmp_path, {"crm": {"client_id": "x"}}))

    def test_the_module_builds_an_instance_without_a_type(self, tmp_path, monkeypatch, keyring):
        monkeypatch.setenv("KIRAK_INTEGRATION_GH_CLIENT_SECRET", "secret")
        manifest = load_manifest(self._project(tmp_path, {"gh": {"profile": "github", "client_id": "x"}}))
        module = IntegrationsModule(db_pool=None, auth=None, kirak=None,
                                    kirak_instance=SimpleNamespace(manifest=manifest))
        assert module.instance("gh") is not None

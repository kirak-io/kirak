# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""auth.social.<provider>.scope: an app can ask a provider for more scopes, and GitHub, which
social-core asks for none, is always asked for user:email so a private email comes back."""
from types import SimpleNamespace
from urllib.parse import unquote

import pytest
from social_core.backends.discord import DiscordOAuth2
from social_core.backends.github import GithubOAuth2

from kirak.auth.social import FastAPIStrategy, KirakStorage
from kirak.catalog.specs.auth import social_settings
from kirak.core.manifest import KirakManifest
from tests.test_validation.test_validate import _codes, _project, _validate


def _backend(backend_cls, **social):
    manifest = KirakManifest()
    manifest.auth.social = dict(social)
    strategy = FastAPIStrategy(storage_class=KirakStorage, get_data={}, session={},
                               kirak=SimpleNamespace(manifest=manifest))
    return backend_cls(strategy, redirect_uri="https://x.example/cb")


class TestGithubScope:
    def test_github_is_asked_for_the_email_scope(self):
        assert _backend(GithubOAuth2).get_scope() == ["user:email"]

    def test_the_authorize_url_carries_it(self):
        assert "scope=user:email" in unquote(_backend(GithubOAuth2).auth_url())

    def test_an_app_scope_is_added_to_it(self):
        scope = _backend(GithubOAuth2, github={"scope": ["read:org"]}).get_scope()
        assert scope == ["user:email", "read:org"]

    def test_a_scope_string_is_split_on_commas_and_spaces(self):
        scope = _backend(GithubOAuth2, github={"scope": "read:org, repo gist"}).get_scope()
        assert scope == ["user:email", "read:org", "repo", "gist"]

    def test_the_email_scope_is_not_listed_twice(self):
        scope = _backend(GithubOAuth2, github={"scope": ["user:email", "repo"]}).get_scope()
        assert scope == ["user:email", "repo"]


class TestOtherProviders:
    def test_an_app_scope_is_added_to_the_backends_default(self):
        scope = _backend(DiscordOAuth2, discord={"scope": ["guilds"]}).get_scope()
        assert set(scope) == {"identify", "email", "guilds"}

    def test_a_provider_without_a_scope_setting_keeps_its_default(self):
        assert set(_backend(DiscordOAuth2).get_scope()) == {"identify", "email"}


class TestCatalogAndValidate:
    @pytest.mark.parametrize("block", ["github", "discord", "google-oauth2", "apple-id"])
    def test_every_block_lists_scope(self, block):
        assert "scope" in social_settings(block)

    @pytest.mark.parametrize("block", ["github", "google-oauth2", "apple-id"])
    def test_validate_accepts_scope(self, tmp_path, block):
        manifest = {"auth": {"social_providers": [block], "social": {block: {"scope": ["email"]}}}}
        problems = _validate(_project(tmp_path, manifest=manifest))
        assert "social_setting_not_allowed" not in _codes(problems), problems

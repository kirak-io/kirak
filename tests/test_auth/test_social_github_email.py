# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""GitHub lists the user's emails with a verified flag and a visibility each. Core reads them:
the listed email is verified when GitHub says so, and an app can refuse a first sign-in whose email
is private (require_public_email) or not verified (require_verified_email).
"""
from types import SimpleNamespace

import pytest
from social_core.backends.github import GithubOAuth2

from kirak.auth.social import accounts
from kirak.auth.social.pipeline import (
    SocialIdentity,
    provider_private_email,
    provider_verified_email,
    social_identity,
)
from kirak.auth.social.storage import KirakStorage
from kirak.auth.social.strategy import FastAPIStrategy
from kirak.core.exceptions import KirakException
from kirak.core.manifest import KirakManifest
from tests.test_auth.test_social_accounts import ADMIN, _FakeKirak, _auth
from tests.test_validation.test_validate import _codes, _project, _validate

EMAIL = "ada@example.com"


def _entry(email=EMAIL, verified=True, visibility="public", primary=True):
    return {"email": email, "primary": primary, "verified": verified, "visibility": visibility}


def _response(*entries, email=EMAIL):
    return {"id": 1, "login": "ada", "email": email, "emails": list(entries)}


def _identity(verified=True, private=False, **settings):
    return SocialIdentity(provider="github", uid="g-1", details={"email": EMAIL}, extra_data={},
                          email_verified=verified, email_private=private, **settings)


class TestListedEmail:
    @pytest.mark.parametrize("verified, expected", [(True, True), (False, False)])
    def test_the_verified_flag_of_the_listed_email_counts(self, verified, expected):
        response = _response(_entry(verified=verified))
        assert provider_verified_email(response, "github") is expected

    def test_only_the_users_email_counts(self):
        response = _response(_entry(email="other@example.com", verified=True), _entry(verified=False))
        assert provider_verified_email(response, "github") is False

    def test_the_match_ignores_case(self):
        response = _response(_entry(email="Ada@Example.com", verified=True))
        assert provider_verified_email(response, "github") is True

    @pytest.mark.parametrize("response", [
        {},
        {"email": EMAIL},
        {"email": EMAIL, "emails": []},
        {"email": EMAIL, "emails": [_entry(email="other@example.com")]},
        {"email": "", "emails": [_entry()]},
    ])
    def test_without_a_matching_entry_the_email_is_unverified(self, response):
        assert provider_verified_email(response, "github") is False

    def test_another_providers_list_is_not_trusted(self):
        assert provider_verified_email(_response(_entry(verified=True)), "facebook") is False

    @pytest.mark.parametrize("visibility, expected", [("private", True), ("public", False), (None, False)])
    def test_private_email(self, visibility, expected):
        assert provider_private_email(_response(_entry(visibility=visibility)), "github") is expected

    def test_private_email_is_only_read_for_github(self):
        assert provider_private_email(_response(_entry(visibility="private")), "facebook") is False


class TestSocialCoreOutput:
    def test_the_list_and_the_chosen_email_come_from_social_core(self, monkeypatch):
        """Pins what Core reads: social-core keeps the list in response["emails"] and sets
        response["email"] to the primary one, also when the profile email is empty (private)."""
        emails = [_entry(email="old@example.com", verified=False, primary=False, visibility=None),
                  _entry(visibility="private")]

        def _user_data(self, access_token, path=None):
            return emails if path == "/emails" else {"id": 1, "login": "ada", "email": None}

        monkeypatch.setattr(GithubOAuth2, "_user_data", _user_data)
        response = GithubOAuth2(FastAPIStrategy(KirakStorage)).user_data("token")
        assert response["email"] == EMAIL
        assert provider_verified_email(response, "github") is True
        assert provider_private_email(response, "github") is True


class TestSettings:
    @pytest.mark.parametrize("block, verified, public", [
        ({}, False, False),
        ({"require_verified_email": True}, True, False),
        ({"require_public_email": True}, False, True),
        ({"require_verified_email": False, "require_public_email": False}, False, False),
    ])
    def test_the_requirements_are_read_from_the_provider_block(self, block, verified, public):
        manifest = KirakManifest()
        manifest.auth.social = {"github": block}
        strategy = FastAPIStrategy(KirakStorage, kirak=SimpleNamespace(manifest=manifest))
        identity = social_identity(GithubOAuth2(strategy), {"email": EMAIL}, uid="1",
                                   response=_response(_entry(verified=True, visibility="private")))
        assert (identity.require_verified_email, identity.require_public_email) == (verified, public)
        assert (identity.email_verified, identity.email_private) == (True, True)

    def test_validate_accepts_the_settings_on_github(self, tmp_path):
        block = {"require_verified_email": True, "require_public_email": True}
        manifest = {"auth": {"social_providers": ["github"], "social": {"github": block}}}
        assert "social_setting_not_allowed" not in _codes(_validate(_project(tmp_path, manifest=manifest)))

    def test_validate_accepts_require_verified_email_on_google(self, tmp_path):
        manifest = {"auth": {"social_providers": ["google-oauth2"],
                             "social": {"google-oauth2": {"require_verified_email": True}}}}
        assert "social_setting_not_allowed" not in _codes(_validate(_project(tmp_path, manifest=manifest)))

    def test_validate_rejects_require_public_email_on_another_provider(self, tmp_path):
        manifest = {"auth": {"social_providers": ["discord"],
                             "social": {"discord": {"require_public_email": True}}}}
        assert "social_setting_not_allowed" in _codes(_validate(_project(tmp_path, manifest=manifest)))


class TestFirstSignIn:
    async def test_a_private_email_is_refused_when_required(self):
        kirak = _FakeKirak()
        with pytest.raises(KirakException) as exc_info:
            await accounts.sign_in(_auth(kirak), _identity(private=True, require_public_email=True))
        assert (exc_info.value.code, exc_info.value.status_code) == ("SOCIAL_EMAIL_PRIVATE", 403)
        assert "make your email public" in exc_info.value.message
        assert kirak.tables["users"] == [] and kirak.tables["auth_social"] == []

    async def test_an_unverified_email_is_refused_when_required(self):
        kirak = _FakeKirak()
        with pytest.raises(KirakException) as exc_info:
            await accounts.sign_in(_auth(kirak), _identity(verified=False, require_verified_email=True))
        assert (exc_info.value.code, exc_info.value.status_code) == ("EMAIL_NOT_VERIFIED", 403)
        assert "GitHub" in exc_info.value.message
        assert kirak.tables["users"] == [] and kirak.tables["auth_social"] == []

    async def test_an_unverified_email_does_not_reach_an_existing_account(self):
        kirak = _FakeKirak(users=[ADMIN])
        with pytest.raises(KirakException) as exc_info:
            await accounts.sign_in(_auth(kirak), _identity(verified=False, require_verified_email=True))
        assert exc_info.value.code == "EMAIL_NOT_VERIFIED"
        assert kirak.tables["auth_social"] == []

    async def test_a_public_verified_email_creates_a_verified_account(self):
        kirak = _FakeKirak()
        user = await accounts.sign_in(_auth(kirak), _identity(require_public_email=True, require_verified_email=True))
        assert (user["email"], user["is_verified"]) == (EMAIL, True)
        assert len(kirak.tables["auth_social"]) == 1

    async def test_without_the_settings_nothing_is_refused(self):
        user = await accounts.sign_in(_auth(_FakeKirak()), _identity(verified=False, private=True))
        assert user["is_verified"] is False

    async def test_a_returning_user_is_not_refused(self):
        """The requirements apply when an account is found or created by email, not to a link."""
        link = {"id": 5, "provider": "github", "uid": "g-1", "user_id": 1}
        kirak = _FakeKirak(users=[ADMIN], links=[link])
        identity = _identity(verified=False, private=True, require_public_email=True, require_verified_email=True)
        assert (await accounts.sign_in(_auth(kirak), identity))["id"] == 1

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Discord's own `verified` flag counts as a verified email. The no-email refusal is
tested with the account part, in test_social_accounts.py."""
from types import SimpleNamespace

import pytest

from kirak.auth.social import accounts, pipeline
from kirak.core.exceptions import KirakException
from tests.test_auth.test_social_accounts import _auth

VICTIM = {"id": 1, "email": "x@example.com", "role": "admin", "is_verified": False}
VERIFIED_VICTIM = {**VICTIM, "is_verified": True}


class _Kirak:
    def __init__(self, victim=VICTIM):
        self.victim = victim

    async def fetch(self, model, where=None, **options):
        filters = {**(where or {}), **options}
        if model == "users" and filters.get("email") == self.victim["email"]:
            return {"data": [dict(self.victim)]}
        return {"data": []}

    async def create(self, model, data, **options):
        payload = {"data": data, **options}
        return {"data": {"id": 9}}


def _identity(backend_name, response):
    backend = SimpleNamespace(name=backend_name, extra_data=lambda *args: {}, setting=lambda name, default: default)
    return pipeline.social_identity(backend, {"email": "x@example.com"}, uid="u1", response=response)


class TestDiscordVerifiedFlag:
    async def test_a_verified_discord_email_links_an_existing_account(self):
        user = await accounts.sign_in(_auth(_Kirak(VERIFIED_VICTIM)), _identity("discord", {"verified": True}))
        assert user["role"] == "admin"

    async def test_an_unverified_discord_email_is_not_linked(self):
        with pytest.raises(KirakException) as exc_info:
            await accounts.sign_in(_auth(_Kirak()), _identity("discord", {"verified": False}))
        assert exc_info.value.code == "SOCIAL_EMAIL_NOT_VERIFIED"

    async def test_the_flag_means_something_else_for_other_providers(self):
        """Only Discord's `verified` is about the email; any other provider's is not trusted."""
        with pytest.raises(KirakException) as exc_info:
            await accounts.sign_in(_auth(_Kirak()), _identity("github", {"verified": True}))
        assert exc_info.value.code == "SOCIAL_EMAIL_NOT_VERIFIED"

    @pytest.mark.parametrize("backend_name,verified", [("discord", True), ("github", False), ("", False)])
    def test_provider_verified_email(self, backend_name, verified):
        assert pipeline.provider_verified_email({"verified": True}, backend_name) is verified

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The verify_email operation (POST /auth/verify-email): the token of a verification link marks the address
verified, and every other token is refused with a code."""
import json
import time
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from kirak.auth.operations.verify_email import _verify_email
from kirak.core.exceptions import KirakException, ValidationError

KEY = Fernet.generate_key().decode()
USER = {"id": 7, "email": "a@example.com", "is_verified": False}


class FakeKirak:
    def __init__(self, users):
        self.users = users

    async def fetch(self, model, where=None, **options):
        params = {**(where or {}), **options}
        return {"data": [u for u in self.users if u["id"] == params["id"] and u["email"] == params["email"]]}

    async def update(self, model, where=None, data=None, **options):
        params = {"where": where or {}, "data": data, **options}
        for user in self.users:
            if user["id"] == params["where"]["id"]:
                user.update(params["data"])


def _auth(users):
    return SimpleNamespace(config=SimpleNamespace(verification_key=KEY), kirak=FakeKirak(users))


def _token(user_id=7, email="a@example.com", expires_in=3600, key=KEY, link_type="email_verification"):
    data = {"user_id": user_id, "email": email, "type": link_type, "exp": time.time() + expires_in}
    return Fernet(key).encrypt(json.dumps(data).encode()).decode()


async def _verify(users, token):
    return await _verify_email(_auth(users), "auth", {"token": token})


async def test_a_valid_token_verifies():
    users = [dict(USER)]
    result = await _verify(users, _token())
    assert result["data"] == {"user_id": 7, "email": "a@example.com", "is_verified": True}
    assert users[0]["is_verified"] is True


async def test_a_missing_token_is_a_validation_error():
    with pytest.raises(ValidationError):
        await _verify([dict(USER)], "")


@pytest.mark.parametrize("token", [
    "not-a-token", _token(expires_in=-60), _token(key=Fernet.generate_key().decode()),
    _token(link_type="password_reset"), _token(user_id=8), _token(email="changed@example.com"),
], ids=["not-a-token", "expired", "other-key", "reset-link", "unknown-user", "address-changed"])
async def test_any_other_token_is_refused(token):
    users = [dict(USER)]
    with pytest.raises(KirakException) as exc:
        await _verify(users, token)
    assert (exc.value.code, exc.value.status_code) == ("INVALID_VERIFICATION_TOKEN", 400)
    assert users[0]["is_verified"] is False


async def test_an_address_already_verified_is_409():
    with pytest.raises(KirakException) as exc:
        await _verify([{**USER, "is_verified": True}], _token())
    assert (exc.value.code, exc.value.status_code) == ("EMAIL_ALREADY_VERIFIED", 409)

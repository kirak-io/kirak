# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""During a key rotation (KIRAK_AUTH_JWT_OLD_SECRET_KEY set to the previous key), an
access token signed with the previous key works until it expires. Before, only refresh honoured
the previous key: request authentication answered 401 to every such token."""
from types import SimpleNamespace

import jwt
import pytest
from starlette.requests import Request

from kirak.auth.operations import get_current_user as gcu
from kirak.auth.utils.jwt import generate_access_token, generate_refresh_token, verify_signature
from kirak.core.exceptions import AuthenticationError

OLD = "old-secret-key-must-be-at-least-32-bytes!!"
NEW = "new-secret-key-must-be-at-least-32-bytes!!"
USER = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "email": "alice@example.com", "role": "user"}
STRONG = "SecureP@ss1word!"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    monkeypatch.delenv("KIRAK_AUTH_JWT_REFRESH_SECRET_KEY", raising=False)
    monkeypatch.delenv("KIRAK_AUTH_JWT_REFRESH_OLD_SECRET_KEY", raising=False)


def _signed_with_old_key(monkeypatch, expires_seconds=3600, refresh=False):
    """A token signed before the rotation, then the rotation: NEW current, OLD kept."""
    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", OLD)
    token = generate_refresh_token(USER) if refresh else generate_access_token(USER, expires_seconds=expires_seconds)
    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", NEW)
    monkeypatch.setenv("KIRAK_AUTH_JWT_OLD_SECRET_KEY", OLD)
    return token


def _request(token):
    return Request({"type": "http", "method": "GET", "path": "/posts/fetch",
                    "headers": [(b"authorization", f"Bearer {token}".encode())]})


def _auth():
    auth = SimpleNamespace(config=SimpleNamespace(cookie_name=""), logger=__import__("logging").getLogger("t"))
    auth.kirak = SimpleNamespace(db=object())
    return auth


class TestRequestAuthentication:
    async def test_an_old_key_token_works_during_the_rotation(self, monkeypatch):
        token = _signed_with_old_key(monkeypatch)
        caller = (await gcu.get_auth_dependency(_auth())("posts", _request(token)))["data"]
        assert (caller["user_id"], caller["role"]) == ("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "user")

    async def test_a_new_key_token_works(self, monkeypatch):
        _signed_with_old_key(monkeypatch)
        token = generate_access_token(USER)
        caller = (await gcu.get_auth_dependency(_auth())("posts", _request(token)))["data"]
        assert caller["user_id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007"

    async def test_once_the_old_key_is_cleared_the_token_is_refused(self, monkeypatch):
        token = _signed_with_old_key(monkeypatch)
        monkeypatch.delenv("KIRAK_AUTH_JWT_OLD_SECRET_KEY")
        with pytest.raises(AuthenticationError) as exc_info:
            await gcu.get_auth_dependency(_auth())("posts", _request(token))
        assert exc_info.value.code == "INVALID_TOKEN"

    async def test_an_expired_old_key_token_is_token_expired(self, monkeypatch):
        token = _signed_with_old_key(monkeypatch, expires_seconds=-60)
        with pytest.raises(AuthenticationError) as exc_info:
            await gcu.get_auth_dependency(_auth())("posts", _request(token))
        assert exc_info.value.code == "TOKEN_EXPIRED"

    async def test_an_old_key_refresh_token_is_not_an_access_token(self, monkeypatch):
        token = _signed_with_old_key(monkeypatch, refresh=True)
        with pytest.raises(AuthenticationError) as exc_info:
            await gcu.get_auth_dependency(_auth())("posts", _request(token))
        assert exc_info.value.code == "INVALID_TOKEN"

    def test_a_token_from_another_key_is_refused(self, monkeypatch):
        monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "someone-else-key-at-least-32-bytes-long!!")
        token = generate_access_token(USER)
        monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", NEW)
        monkeypatch.setenv("KIRAK_AUTH_JWT_OLD_SECRET_KEY", OLD)
        with pytest.raises(jwt.InvalidTokenError):
            verify_signature(token, "access")
